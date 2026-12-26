# VM memory and collection boundaries

## Retention baseline

On Linux, run `make vm` and `python3 -m tests.measure_retention` from the
repository root. Each workload calls a function repeatedly in one VM. The
control allocates an acyclic vector. The other workloads link a vector and
map, call a captured closure, await a detached task, or update one shared
cell. Each workload runs at both sizes with a fresh VM.

| Workload | Python peak bytes (1k / 20k) | Rust RSS KiB (1k / 20k) |
| --- | ---: | ---: |
| Control | 564670 / 563350 | 5172 / 5288 |
| Mutual containers | 800606 / 837984 | 6116 / 22376 |
| Closure | 744337 / 748113 | 5604 / 8896 |
| Detach and await | 566064 / 565840 | 5292 / 5236 |
| Shared cell | 1116038 / 1117670 | 5944 / 11120 |

Python uses `tracemalloc` after compilation. After VM teardown and explicit
`gc.collect()`, all runs had a net change of zero tracked vectors, maps,
promises, tasks, frames and closures. Rust samples `/proc` after the loop
while the VM is still alive. RSS includes the executable, allocator and
worker stacks. Compare growth within a column; these metrics measure different
things. The mutual-container workload is the clearest candidate for a Rust
prototype. RSS alone cannot locate the retained edges in the other workloads.

## Ownership and roots

Python objects use host reference counting and cyclic GC. Rust VM-local
mutable objects use `Rc<RefCell<_>>`. A vector and map that refer to each
other can keep both strong counts positive after the last external reference
goes away. Formatting path identities are temporary and do not own values.

For Rust, follow these edges in `runtime/src/vm/value.rs` and `exec.rs`:

- The main task owns the global frame. Active and suspended tasks own their
  current frame, return frames, deferred values, watched promise and any
  transaction. A transaction also holds the restart frame and working values.
- Frame slots and static parents are strong edges. Closures own defining
  frames. A surviving closure keeps captured slots alive across returns.
- Struct and enum fields, vector items, ordered map entries, promise results
  and failures carry values. Promise callbacks own waiting continuations and
  tasks. Producer IDs are bookkeeping, not object references.
- The VM owns the return register, method table, hooks and decorators, active
  task stack, timers, failed promises, I/O pending entries and runtime waits.
  Include values held in local variables during dispatch, error propagation,
  implicit calls, native methods and scheduler handoffs.
- `thread.rs` copies values across VM boundaries into indexed `SendGraph`
  payloads. Shared cells, queues, jobs and replies retain these graphs under
  the runtime mutex. Their node indices are local to the graph. A worker
  materializes its own VM-local objects. A collector must never traverse a
  foreign VM's `Rc` cells. File and socket tables own native resources; handle
  IDs do not transfer ownership of those tables to the value graph.

## Collection candidates

Use the owning VM thread between completed instructions, after publishing
results and releasing all mutable borrows. At scheduler boundaries, finish
moving pending values into their destination before collecting. Exclude
native callbacks, implicit calls, transaction commits and graph copies until
their temporary references are accounted for. Never run collection under the
shared runtime lock or run Mah code while breaking edges.

A tracing collector needs a complete root set, including transient locals.
Reference counting with cycle detection can instead subtract internal edges
from strong counts in a closed candidate graph, then mark from every remaining
external owner. This preserves unenumerated stack references, but requires
complete edge accounting and weak registration that does not itself keep
objects alive. Measure reclaimed objects, peak memory, throughput and pauses
on the same workloads, including concurrent workers, before choosing a design.

## Rust cycle prototype

Build separately to keep the default VM available for comparisons:

```sh
cargo build --manifest-path runtime/Cargo.toml --release --features cycle-prototype --target-dir /tmp/codera/mah-prototype
python3 -m tests.measure_retention
MAH_VM=/tmp/codera/mah-prototype/release/mah-vm MAH_CYCLE_STATS=1 python3 -m tests.measure_retention
MAH_VM=/tmp/codera/mah-prototype/release/mah-vm python3 -m tests.measure_retention --check-cycles
```

`runtime/src/vm/cycles.rs` registers literal vectors and maps weakly. After
1024 allocations, the next completed outer instruction outside a transaction
can run a pass. It subtracts internal edges and the pass's temporary owners
from strong counts, marks reachable nodes iteratively, then clears only
unreachable containers. Untracked edges count as external owners. This
conservatively retains cycles through frames, closures, promises or other
untracked objects. It does not cover containers created by natives or worker
graph materialization. Small runs may finish before a pass.

`--check-cycles` runs the two-worker workload three times. It checks the
captured values and requires each worker to reclaim at least 38,976 of the
40,000 objects in discarded cycles. This allows one unfinished 1,024-object
batch per worker. The check measures the prototype's collection interval;
it does not impose a latency or RSS threshold on different machines.

Two workers each created 20,000 mutual cycles while retaining a captured
cycle. Both builds returned the expected sum of 11. In two batches of three
runs, median peak RSS fell from 40,660–40,724 to 7,716–7,784 KiB. Median
elapsed time to the checkpoint was 63.7–73.7 ms without collection and
52.4–66.8 ms with collection (about 543–628k and 599–763k requests/s,
including startup). Each worker reclaimed 39,932 objects in 39 passes;
the longest observed pause was 814 µs. These
are local measurements, not a release budget. A growing live set can make
each pass more expensive. Full tracing would require tracking the additional
roots above and handling the native stack; it has not been benchmarked.
