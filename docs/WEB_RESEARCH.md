# Mah on the web: architecture and experiments

See the [P14–P18 milestone checklist](MILESTONE_WEB.md) for the implementation sequence and completion requirements.

This is a proposal for [P14 and P15](PERFORMANCE_ROADMAP.md#p14-tree-shaking-and-lean-aot-bundles) and the framework work that follows. Names and examples below are sketches. The first deliverable should be a small, interactive page that can be built twice, once as an ES module and once as Wasm with a JS loader. Both builds should use the same Mah source and browser API. Keep the native server as a separate build.

## What the experiments showed

Using `mah.compiler.driver.compile_to_program(text=..., target="release")` with default optimizations:

| Source | Instructions | Functions | Native references |
| --- | ---: | ---: | ---: |
| `print(1)` | 5 | 1 | 1 |
| `import async from "std:async"` followed by `print(1)` | 990 | 60 | 5 |
| `import fs from "std:fs"` followed by `print(1)` | 1,763 | 98 | 21 |

The last case retains 20 `fs.*` references. [Lowering](../mah/bytecode/lower.py) optimizes code and compacts pools, but [pool compaction](../mah/bytecode/compact.py) alone cannot remove whole declarations. Rejecting every native listed in the unpruned program would make an unused import a browser build error.

For a second experiment, compile this source with the same settings:

```mah
let count = 0
fn click() { count = count + 1; count }
fn unused() { print(999) }
```

The compiler emits a closure and an `add` that reads and writes an outer slot. I checked that instruction pattern, extracted the two constants, and translated only the `click` root into three small programs. The JS version used a module variable and BigInt. The Rust versions used a checked `i64` global or a thread-local `Decimal` using Mah's `runtime/src/{decimal,bigint}.rs`, with `format().parse()` to return an `i64`. The Python VM with two `print(click())` calls and all three Node 24.22.3 runs returned 1 then 2.

| Artifact | Raw bytes | Brotli bytes |
| --- | ---: | ---: |
| JS module | 46 | 51 |
| Wasm, checked integer | 13,767 | 4,982 |
| Wasm, Decimal addition and conversion | 37,693 | 14,126 |
| JS streaming loader, shared by either Wasm version | 115 | 79 |

Rust 1.100.0, `rustc --edition=2024 --target=wasm32-unknown-unknown --crate-type=cdylib -Copt-level=z -Clto -Cpanic=abort -Cstrip=symbols`, then `brotli -q 11 -c`. Loader: `export async function load(url){return (await WebAssembly.instantiateStreaming(fetch(url))).instance.exports.click}`.

These are fixture-specific translations, not a general compiler or browser benchmark. They omit DOM, scheduling, general closures and error handling. The integer variant traps on overflow and the Decimal variant includes conversion costs. The difference is a reason to measure runtime helpers individually. It does not justify changing Mah's number semantics or predicting application sizes.

## One compiler, two outputs

Reuse preprocessing, resolution, type checking and optimized `Program` from [the compiler driver](../mah/compiler/driver.py). Preserve module identity and source spans through preprocessing. Start with a shared reachability pass over the resolved program before codegen, then derive the exact helper set from retained lowered instructions. Keep `.mahc` as the native contract. Avoid a second parser or a separate JS interpretation of Mah source.

* **JS first for the interactive prototype.** Emit ES modules with lexical bindings for captures and explicit helpers for Mah values, calls and errors. Use JS promises and host objects behind a typed interface. JS numbers, truthiness, equality and exceptions aren't interchangeable with Mah's. Use the Python and Rust conformance cases to decide where direct JS operations are safe.
* **Wasm AOT in parallel for the size and parity experiment.** Reuse the portable lowering and helper conventions from `runtime-llvm`, emitting a `wasm32` object and linking selected Rust helpers with `wasm-ld`. The [current backend](../runtime-llvm/README.md) targets Linux and can restart in an external VM. Separate target-independent lowering from the native loader, JIT and fallback. A browser cannot replay a partially executed event. Report unsupported reachable operations at build time with a source location and call path.
* **Alternative for early compatibility:** port a stripped interpreter to Wasm and load pruned MAHC. This could cover more operations sooner but a generic dispatch loop keeps handlers reachable even when the program never uses them. Measure it as a baseline before choosing it for production. Avoid shipping both AOT code and a complete bytecode copy by default.

Use a shared browser binding description for both outputs. For Wasm, start with UTF-8 pointer/length pairs, opaque integer handles for JS objects, and callback IDs referencing live Mah closures. Define who owns each allocation and when handles expire. For JS, use direct objects behind the same Mah API. Generate only the imports and glue actually used. Avoid exposing a general JS evaluator or a single dynamic native dispatcher.

### What survives a build

1. Root each entry separately: startup, observable module initialization, explicit host exports, worker jobs and registered callbacks. A function called only by a click must survive. An unused export in an imported package need not survive. Keep observable initializers in order, including throws. Prove purity before dropping an initializer.
2. Follow captures, function values, method and trait candidates, decorators, hooks, error handlers and reflection. Keep uncertain candidates conservatively. Report why a declaration survived, especially when reflection retained a whole package.
3. Validate the remaining capabilities for the target. Compact code, slots, native IDs, metadata and pools together. Test both an unused filesystem import and a reachable `fs.read_text` through a callback. The first should leave no filesystem symbols; the second should produce a diagnostic.
4. Link fine-grained runtime helpers, with optional dependencies isolated by feature. The [native crate](../runtime/Cargo.toml) currently depends on regex, TLS and roots together. Use direct helper calls, section elimination, size optimization and LTO, then compare with and without `wasm-opt -Oz`. Inspect the final image and JS imports, not just compiler counts. Keep debug maps separate.

Track raw, gzip and Brotli bytes for **all initial requests** including glue, plus lazy worker and route bytes separately. Start with empty, counter, keyed list, fetch, worker and [Night Shelf](PERFORMANCE_ROADMAP.md#p15-browser-webassembly) fixtures. Record cold first render, first usable click, warm updates and retained memory. Set budgets after measuring the real builds. Compare adding a single feature to the same baseline to find unexpected dependencies.

## Browser capabilities and concurrency

Use target-specific implementations behind the same library surface where semantics agree. Start with collections, bytes, strings, JSON, math, URL, timers and console output. Check actual transitive dependencies; test regex and decimal behavior before substituting JS primitives. Keep filesystem paths, subprocesses, raw sockets, TLS configuration and listeners server-only. `std:http` currently uses sockets and supports serving; expose browser Fetch separately, with cancellation, CORS and browser-controlled headers. A user-selected file or IndexedDB is a different capability from `std:fs`.

Expose typed `web:dom` operations for element creation, text, attributes, properties, insertion, removal, focus and events. Add separate modules for fetch, storage, history and animation. Callbacks need explicit unsubscribe and disposal. Keep DOM handles on the page thread. Event operations such as `preventDefault` must happen synchronously during dispatch.

| Execution mode | Contract |
| --- | --- |
| `detach` and `.await` | Cooperative tasks on the event loop. Suspend the whole calling chain at a pending await, including through ordinary functions, `try` and `defer`. Use resumable frames in Wasm and async lowering in JS. Preserve synchronous execution where no suspension is needed. Test ordering against the VMs. |
| Thread polyfill | A local queue per logical thread, with snapshot-at-submit semantics, capacity, close, join and error propagation. Yield between jobs. This gives concurrency but a CPU loop still blocks the page. |
| Dedicated Workers | Separate instances with a message protocol. Start with named jobs and typed inputs. Send a job ID and encoded arguments, then add capture/global snapshots to support arbitrary `detach(t)` closures. Load worker assets lazily. |

[`std:thread`](../mah/std/thread.mh) copies globals, captures, arguments and results. Preserve aliases and cycles within the copied graph. [Structured clone](https://developer.mozilla.org/en-US/docs/Web/API/Web_Workers_API/Structured_clone_algorithm) cannot copy functions or DOM nodes. Encode Mah closures as known code IDs plus sendable environments, and reject unsupported values. Do not silently rerun failed jobs locally. Local queues can share an in-process coordinator; cross-worker channels, semaphores and transactional refs need a separate protocol. Initially diagnose unsupported combinations. [Shared Wasm memory](https://developer.mozilla.org/en-US/docs/Web/JavaScript/Reference/Global_Objects/SharedArrayBuffer#webassembly_shared_memory) needs secure, cross-origin-isolated deployment and is optional for message-based workers.

## Signals and markup

Build the framework in Mah over the binding layer. A component runs once per mount. A signal read records the current subscriber; writes invalidate dependents. Batch updates, recompute derived values before effects, and remove stale dependencies when a conditional changes. Give each component and keyed list item a lifetime that owns effects, listeners and pending work. Unmount cancels work and releases callbacks. Test repeat mount/unmount and long-running updates: releasing DOM handles alone does not reclaim cyclic Mah closures.

Start with ordinary Mah functions and keyword arguments. This is a proposed API, using explicit thunks so the read happens inside a tracked binding:

```mah
fn Counter() {
    let count = signal(0)
    button(
        on_click: fn(event) { count.set(count.get() + 1) },
        children: ["Clicks: ", text(fn() { count.get() })]
    )
}
```

The click should update one text node, leaving focus and the button intact. Add conditional regions and keyed lists before form bindings, async resources and animations. Forms need live properties such as `value` and `checked`, not just attributes. Fetch resources need cancellation and stale-result suppression. Animation cleanup belongs to the same lifetime as the element.

| Markup approach | Tradeoff |
| --- | --- |
| Mah builders | Existing syntax, formatter, types and LSP. Easy to write reusable components and loops. Verbose for nested HTML and requires explicit reactive bindings. |
| HTML templates with typed holes | Natural for designers and static pages. Compile a static skeleton once and attach bindings at known positions. Needs a real template parser, source maps and escaping rules for each context. Avoid runtime string interpolation into HTML. |
| Inline `view { ... }` with tags | Best candidate for a dedicated syntax if builders become cumbersome. A scoped grammar avoids ambiguity with `<` comparisons. Requires parser recovery, formatter, tree-sitter and LSP changes, plus rules for whitespace, components and control flow. |

Try the same form and keyed list in builders and a scoped template before choosing syntax. A possible later spelling is `view { <button on:click={increment}>Clicks: {count.get()}</button> }`. Lower dynamic text to the same thunk as the builder. Evaluate event handlers as callbacks, not reactive text. Keep ordinary Mah control flow for component logic. Compile static subtrees into reusable templates and dynamic positions into direct updates. Use the same representation for server rendering later, with context-aware escaping and stable hydration markers.

## Multi-entry builds and server functions

Extend [the existing manifest](../mah/project/manifest.py) with named entries, preserving single-entry projects. Proposed example:

```toml
[entries.app]
source = "src/app.mh"
target = "browser-wasm"

[entries.search]
source = "src/search.mh"
target = "worker-wasm"

[entries.server]
source = "src/server.mh"
target = "native"
```

Use a validated build graph with explicit dependencies, outputs and per-entry capabilities. Emit a manifest mapping logical names to hashed assets, loaders and worker URLs. Build into staging and publish the matching set together. Start with independent bundles; share chunks only when the measured transfer savings justify extra requests. Later let a host-side `build.mh` declare the same graph for code generation, custom tasks and conditional entries. Keep build-time code out of application roots.

For full stack, start with one explicitly exported server operation, for example `create_todo(input: NewTodo) -> Todo`. Generate a browser stub, a native route and codecs from a shared, closed schema. The client import resolves to the stub before traversal of the server implementation. Keep server dependencies, secrets and private source maps out of public assets. Reject `Unknown`, closures and handles at this boundary. Use a lossless wire representation for Decimal, tagged enums and optional fields rather than assuming JS JSON numbers preserve Mah values.

The stub returns a Promise. The native `std:http` handler limits request size, checks the schema version, decodes and validates input, authenticates and authorizes the operation, then calls the implementation. Apply CSRF protection for cookie-authenticated mutations. Return typed validation/domain errors separately from transport failures. Client validation improves feedback; the server always validates again. Test malformed input, unauthorized access, stale clients and duplicate submissions. Start with a static shell and client mount; add server rendering and hydration after the contract works.

## Suggested sequence and exit checks

1. **Compiler slice:** prune the import fixtures and preserve observable initialization, reflection and callback-only roots. Run the counter through actual JS and Wasm emitters and compare with the VMs. Measure the complete artifacts.
2. **Browser slice:** mount a counter in a real browser, await a timer and fetch, and run a checksum in a Worker while the page stays responsive. Check snapshot behavior, cancellation and error propagation. Run Night Shelf's offline renderer against native output.
3. **Framework slice:** build a keyed todo list with a form, derived count and async loading. Verify node identity, focus, cleanup and bounded retained memory. Compare markup options on this example.
4. **Build slice:** publish an app, worker and server together. Change only the worker and verify the correct asset is selected. Verify server-only symbols never enter client artifacts.
5. **Full-stack slice:** submit the form through a generated server function, surface field errors and update the list on success. Test a mismatched deployment and a rejected request before adding routing or hydration.
