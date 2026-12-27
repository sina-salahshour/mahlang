# P14–P18: Mah browser and full-stack development

**Status:** P14.0 in progress. The [research experiments](WEB_RESEARCH.md) establish a baseline, not implementation credit. The [performance roadmap](PERFORMANCE_ROADMAP.md) owns the native optimization work. This document tracks the web delivery path and its acceptance criteria.

## Release outcome

A developer can build a Mah project containing a browser app, a background worker and a native server. The app can target Wasm with a JS loader or standalone JS modules. It uses signals to update the DOM, submits a validated form through a typed server function, and runs CPU work in a Worker. A single build produces a deployable set of matching assets and server routes. Unused application code, stdlib services, runtime helpers and JS bindings are absent from the browser artifacts.

| Milestone | Status | Completed steps | Demonstration |
| --- | --- | ---: | --- |
| [P14 · Modules, reachability and selective linking](#p14--reachability-and-selective-linking) | In progress | 0/5 | A shared module initializes once; unused filesystem code disappears and live callbacks survive. |
| [P15 · Browser targets](#p15--browser-targets) | Planned | 0/9 | The same Mah app runs as JS and Wasm, including async work and Workers. |
| [P16 · Signals and UI](#p16--signals-and-ui) | Planned | 0/6 | A keyed list, form, animated updates and cancellable fetches work on both targets. |
| [P17 · Multi-entry projects](#p17--multi-entry-projects) | Planned | 0/4 | One project builds an app, worker and native server with a shared asset manifest. |
| [P18 · Full stack](#p18--full-stack) | Planned | 0/5 | A browser form invokes a validated native operation and updates the UI. |

### How to close a step

Each step lists its prerequisites, a completion requirement and an unchecked work list. Close it only when every item passes and the requirement is demonstrated through the normal entry point. Record the fixture, command, revision, target/tool versions and result beside the step or link a durable report. Update the progress table with the same change. A prototype, partial inventory row or manual screenshot alone does not close a step.

Apply these checks throughout:

- [ ] Run the relevant existing compiler, VM, project and tooling suites. Compare supported Mah behavior with Python and Rust; document browser-specific differences explicitly. Preserve native `.mahc` compatibility and existing single-entry projects.
- [ ] Exercise each new public surface with a success case, an observable failure and a regression fixture. Browser behavior needs a real browser test; Node is useful for emitter and ABI tests. Run browser release gates in Chromium and Firefox, and verify WebKit before claiming support for it.
- [ ] Check release artifacts, including generated JS and lazy assets. Record size changes and explain newly retained dependencies. Verify diagnostics identify the source and target. Publish usage and limitations with the feature.
- [ ] Keep a target support matrix with `supported`, `mocked`, `restricted`, `rejected` and `pending` states. A reachable unsupported operation must have an approved mock or fail at build time. Use typed capability errors for runtime-dependent conditions such as permission denial. Never restart a partially executed browser program in a fallback VM.

### Dependencies and scope

P14.1–P14.2 can proceed alongside P13. P14.3 and production Wasm reuse validated P13 lowering and helpers; the [P13 gate](MILESTONE_P13_LLVM_RUNTIME_COMPLETENESS.md) remains the prerequisite for releasing native LLVM as a complete runtime. JS and browser API prototypes can proceed earlier. P15 release follows the existing native roadmap. P16 can start on the JS prototype; its release needs both backends. P17 can start once entry roots are defined. P18 requires the published build graph and browser transport.

The first release uses an explicitly supported browser subset, dedicated Workers with isolated heaps, and a native `std:http` server. Shared Wasm memory, general native package loading, server rendering and hydration are separate follow-ups. API and CLI spellings below are proposed contracts; record any changes in the relevant step before implementing callers.

## P14 · Reachability and selective linking

### P14.0 — Replace source concatenation with singleton modules

**Requires:** the current import, package and runtime fixtures. **Complete when:** each resolved module has its own scope and one instance per execution context. In a diamond import, both branches see the same live exports and private state, and initialization runs exactly once. The compiler processes each file separately and links modules without concatenating their source.

Before P14.0, [`mah/preprocessor.py`](../mah/preprocessor.py) inlined each file at most once and renamed its globals. Preserve that once-only behavior while making module identity explicit. Use JS-style static linking and live bindings, with scoped imports for deferred initialization. Keep Mah's existing flat and namespaced import syntax.

- [x] Before changing the compiler, capture existing import behavior and the P14.1 size baselines. Cover relative paths, optional `.mh` suffixes, package aliases, `std:` imports, prelude visibility, cycles, shadowing and import errors.
- [ ] Resolve imports to canonical module IDs using the existing package resolver. Deduplicate equivalent paths and aliases, including a package entry reached relatively. Keep distinct package instances and target-specific implementations separate. Build a dependency graph with original file spans and parse each module independently.
- [ ] Resolve each module's private scope and explicit exports before linking imports. Bind flat names and namespace members to the same exported slots, including functions, values, structs, enums and traits. Preserve type identity, closure captures, reflection and method lookup. Diagnose missing, private and ambiguous exports at the import site.
- [ ] Make imported bindings read-only in the importer. Reads observe reassignment by the exporting module; mutation of a shared object remains visible to all importers. Audit existing writes to imported bindings and document migration to an exported setter where needed.
- [ ] Link declarations before evaluating module bodies. Define deterministic dependency-first initialization in source import order, including cycles. Allow cyclic function references after linking, diagnose reads of uninitialized values with the import chain, and propagate initialization failures without rerunning partial side effects.
- [ ] Support both import forms inside functions and blocks. Resolve the path at compile time; initialize the module and its static dependencies when execution first reaches the import. Keep bindings in the enclosing scope, reuse already initialized modules, and cache failures. Test a cycle broken by moving the import into a function, a skipped branch, repeated calls, shared state, shadowing, and editor visibility. Keep scoped imports as dependency edges for tree shaking and browser capability checks.
- [ ] Give each program instance its own module registry. Reuse a module across entries loaded into the same application context, including lazy chunks. Keep separate page instances, Workers, server processes and test runs isolated. Preserve `std:thread` snapshot semantics. Share server module state across requests in one running server instance.
- [ ] Lower module scopes and live slots through the existing compiler and runtime paths. If the wire format changes, version and document it in `docs/MAHC_FORMAT.md` and retain decoding of older artifacts. Verify Python, Rust and supported LLVM paths; add the same fixtures to JS and Wasm in P15.
- [ ] Test a diamond with a side-effect counter, two aliases, a mutable exported value and a private counter accessed through closures. Assert one initialization, shared identity and visible updates. Also test independent runs, two distinct modules with identical source, safe and failing cycles, failed initialization and private-name isolation.
- [ ] Verify `mah check`, `build`, `run`, `test`, diagnostics, cross-file rename, hover and go-to-definition use the same module graph. Update the package guide, language reference, project templates, website and migration notes. Run the existing native suites and compare intentional behavior changes with the baseline.

**First implementation slice (`14a6186`).** The compiler and LSP parse one source per resolved module, in dependency order, with a shared source map. The graph records repeated imports and back edges. Imported bindings are read-only, and exported function declarations on a back edge link before initialization. Closures check cyclic value initialization when they read the slot. Scoped imports use an initializer closure that caches success or failure; the compiler still resolves the dependency even when execution skips the import.

**Module scope follow-up.** Top-level values now resolve through separate module symbol tables. The source map carries the import site for each reference, so flat value references retain their original spelling. Two flat imports exporting the same name, or two different modules using the same namespace alias in one scope, produce a diagnostic at the second directive. Nested imports can shadow outer ones. Types, function metadata and qualified names still use generated names; source cannot use those names to bypass exports. See `tests.test_module_types.ModuleGraphTests` and `tests.test_decorators.PreprocessorTests` on Python and with `MAH_TEST_VM=rust`. Missing export diagnostics, deferred decorator timing, concurrent initialization and cross-entry sharing remain open.

**Baseline evidence.** Revision `af7ece2`, Python 3.14.10, default optimizations, `target="release"`. Run `python -m unittest tests.test_module_types tests.test_packages tests.test_lsp_packages tests.test_lsp_hover_and_import_nav` and `python -m unittest tests.test_source_map tests.test_source_literals tests.test_stdlib.StdImportTests tests.test_kwargs.ModuleParameterNameTests tests.test_traits.ImportInteropTests tests.test_hooks.ImplicitImportAndMinorTests` (134 and 36 passed before the change). A two-branch import printed `init` once and then `1 2`. A missing closing brace in `lib.mh` was incorrectly attributed to the entry's EOF before separate parsing.

| Fixture | Instructions | Functions | Natives | MAHC bytes |
| --- | ---: | ---: | ---: | ---: |
| Empty | 1 | 1 | 0 | 42 |
| `print(1)` | 5 | 1 | 1 | 79 |
| Unused `std:fs` + `print(1)` | 1,763 | 98 | 21 | 13,679 |
| Unused `std:async` + `print(1)` | 990 | 60 | 5 | 7,477 |
| [Counter with unused function](WEB_RESEARCH.md#what-the-experiments-showed) | 19 | 3 | 1 | 167 |

The initial separate-parser change preserved these counts. To reproduce from the repository root:

```python
from mah.compiler.driver import compile_to_bytes, compile_to_program

for source in (
    "", "print(1)", 'import fs from "std:fs"\nprint(1)',
    'import async from "std:async"\nprint(1)',
    'let count = 0\nfn click() { count = count + 1; count }\nfn unused() { print(999) }',
):
    program = compile_to_program(text=source, target="release")
    print(len(program.code), len(program.functions), len(program.natives),
          len(compile_to_bytes(text=source, target="release")))
```

### P14.1 — Define roots and collect baseline evidence

**Requires:** existing compiler and VM fixtures. **Complete when:** a repeatable report identifies what each entry retains and establishes comparable unpruned baselines.

- [ ] Inventory `mah/compiler/driver.py`, preprocessing, resolution, codegen, `mah/bytecode/lower.py`, optimizer and pool compaction. Preserve module identity, declaration identity and source spans across import renaming.
- [ ] Define roots for entry execution, observable module initialization, explicit host exports, callbacks, worker jobs, tests in test mode and server routes on the server. Make root selection independent per entry.
- [ ] Capture release baselines for empty, `print(1)`, unused `std:fs`, unused `std:async`, counter, reflection, keyed list, fetch, worker, Mahtab and Night Shelf as each fixture becomes available. Record source revision and exact build settings.
- [ ] Add a machine-readable report for retained declarations, instructions, native references, metadata, helper dependencies and reasons for retention. Include a path from a root to a retained declaration.
- [ ] Reproduce the research import cases or explain differences against the pinned revision. Preserve a switch for comparing pruned and unpruned builds.

### P14.2 — Prune the whole program

**Requires:** P14.0–P14.1. **Complete when:** unused packages, exports and transitive dependencies disappear without changing observable execution, including dynamic calls and errors.

- [ ] Traverse resolved declarations before codegen. Follow function values, captures, default arguments, method and trait candidates, decorators, hooks, error handlers and reflection. Conservatively retain candidates when the target cannot be narrowed.
- [ ] Preserve singleton identity, initialization order, side effects and exceptions. Drop an initializer only when its result is unused and its evaluation is proven unobservable. Compare pruned and unpruned diamond and cycle fixtures. Follow scoped imports from reachable statements and remove their dependencies when the containing function or branch is unreachable.
- [ ] Compact functions, slots, jumps, handlers, types, natives, constants, strings, metadata and debug positions. Recompute format requirements and validate the emitted artifact with existing decoders.
- [ ] Check that an unused `std:fs` import retains zero `fs.*` references, an unused export and dead dependency leave no code, and a callback-only function remains callable. Include an imported module with observable startup behavior.
- [ ] Compare pruned and unpruned output, identity, errors and exit status across the reference VMs and Mahtab. Check deterministic output and source locations in debug and release builds.

### P14.3 — Select runtime helpers and native dependencies

**Requires:** P14.2 and the relevant P13 helper implementations. **Complete when:** the linked native image and shipped archive contain only required services and their transitive dependencies, with a verified TLS-on/TLS-off comparison.

- [ ] Derive helper requirements from retained lowered instructions and native references. Account for implicit operations such as formatting, allocation, errors, equality and decimal overflow.
- [ ] Separate portable helpers from OS services. Isolate optional regex, filesystem, socket, TLS and certificate dependencies. Use direct helper calls and link-time elimination instead of an unconditional service registry.
- [ ] Compare symbol maps, dependency reports and packaged files for a scalar program, regex program, plain socket client and TLS client. Verify the TLS client works and the non-TLS images omit TLS and roots.
- [ ] Verify no build-time LLVM dependency ships in the AOT archive. Preserve artifact validation and compare cold launch, warm execution and shipped size against P13.

### P14.4 — Establish the size regression gate

**Requires:** P14.2–P14.3. **Complete when:** a build report detects a deliberately introduced unused dependency and a size regression, and can be reused for browser builds.

- [ ] Measure raw, gzip and Brotli bytes per file and total initial transfer. Separate lazy routes, workers, debug maps and server artifacts. Count JS glue, runtime, Wasm, HTML and any other required initial assets.
- [ ] Record cold startup, first render, first usable interaction, warm updates and retained memory where applicable. Pin compression settings, browser versions, hardware and run counts; report median and spread.
- [ ] Compare one optimization at a time: section elimination, size optimization, LTO, duplicate bytecode removal and later `wasm-opt -Oz`. Keep changes that pass semantic checks and justify their size/performance tradeoff.
- [ ] Set versioned per-fixture budgets from measured production builds, including separate initial and lazy limits. Fail CI on over-budget builds or forbidden symbols. Require measured justification for budget changes. Add browser budgets in P15.9.

## P15 · Browser targets

### P15.1 — Define target profiles and browser stdlib

**Requires:** P14.1; release validation uses P14.2. **Complete when:** every stdlib operation has a documented disposition for each target. `mah check`, `mah build` and the LSP agree for the selected entry: use the real implementation where possible, an approved mock where appropriate, or a build error for unsupported reachable use.

Decide at the level of the operation and how it is used, not the entire imported module. Use the same browser capabilities for JS output and Wasm through its JS host. A browser page and a Worker can have different capabilities even when both compile to JS.

- [ ] Define browser JS, browser Wasm, worker JS, worker Wasm and native profiles separately from debug/release optimization. Specify entry exports, startup, shutdown and host capabilities.
- [ ] Inventory every `mah/std` export, method and transitive native dependency against the runtime inventories. Implement every operation that can preserve its contract in JS, using portable Mah code or a browser binding. Start with strings, bytes, collections, math, JSON, URL, console, timers and async. Verify regex, time, randomness and decimal behavior individually.
- [ ] Select target-specific library implementations before resolution where required. Validate capabilities after pruning. Distinguish browser Fetch from socket-backed `std:http`, and browser storage or file selection from OS paths.
- [ ] Define per-operation mock policies. Allow a documented substitute only where the usage tolerates it, such as a bounded in-memory service for a test explicitly configured for ephemeral storage. Specify observable differences, lifetime and error behavior. Require explicit opt-in for behavior-changing mocks and show the substitution in build reports and LSP hover.
- [ ] Reject unsupported uses with no applicable mock. Never silently report successful persistence, process execution, networking or security checks. Test a mock-enabled entry and a production entry using the same operation, including a use that requires real persistence and must fail.
- [ ] Diagnose reachable process, filesystem, raw socket, TLS configuration, listener and worker DOM access where unsupported. Test dead branches, transitive imports, callback-only calls and uncertain dynamic dispatch. An unused import must neither trigger an error nor ship a mock. Preserve native behavior.
- [ ] Share the entry-specific capability and reachability analysis between the compiler and LSP. Resolve the active entry from project configuration or explicit editor selection. For shared files, label diagnostics by affected entry and show the target, source location, import/call chain and available alternative. When the entry is unknown, expose the ambiguity rather than assuming a browser target.
- [ ] Test one shared module reached by a native server, a browser app and a Worker. Verify a server-only call is legal for the server, rejected for the browser when reachable, and ignored for the Worker when pruned. Switch entries and edit imports or mock settings; verify stale diagnostics clear and LSP results match `mah check` and `mah build`.
- [ ] Publish the support matrix and a fixture per implemented, mocked or rejected surface. Require a disposition for each new stdlib export. Prevent loose type checking from bypassing target restrictions.

### P15.2 — Specify the browser host ABI

**Requires:** P15.1. **Complete when:** both emitters can use the same typed binding definitions and pass a round trip for Unicode, bytes, callbacks, errors and asynchronous completion.

- [ ] Define versioned imports and exports, startup order, host error mapping, promise settlement and reentrant callbacks. Generate JS glue and Mah declarations from the same descriptions.
- [ ] Specify Wasm UTF-8 pointer/length pairs, bounds checks, ownership, allocation and release. Refresh views after memory growth. Define opaque handles and callback IDs with lifetime and stale-handle checks.
- [ ] Map JS objects directly behind the same Mah interface. Preserve exact numbers, `none`, enum tags, aliases and errors where supported. Avoid implicit lossy conversions and arbitrary JS evaluation.
- [ ] Exercise repeated registration/removal, thrown callbacks, malformed buffers, double settlement and disposal during pending work. Verify a minimal binding adds no unrelated host modules.

### P15.3 — Emit standalone JavaScript

**Requires:** P14.2, P15.1–P15.2. **Complete when:** a release ES module generated by the compiler runs the supported conformance fixtures and the counter without a Mah interpreter.

- [ ] Lower optimized `Program` functions, captures, branches and calls into ES modules. Preserve evaluation order, by-reference captures, default and named arguments, and module initialization.
- [ ] Implement or reject each value and instruction class explicitly. Compare exact arithmetic, truthiness, equality, mutation, matching, iterators, exceptions and `defer` with the VMs. Use direct JS operations only where equivalent.
- [ ] Emit only reachable helpers and exports. Provide source maps and source-located diagnostics. Test the counter, a closure that outlives its caller, a thrown error and an unused export in Node and a browser.
- [ ] Check that output runs under a policy disallowing dynamic evaluation and contains no compiler, native runner or generic bytecode interpreter.

### P15.4 — Emit Wasm ahead of time

**Requires:** P14.3, P15.1–P15.2 and relevant P13 lowering. **Complete when:** the same supported counter and value fixtures run in a browser from a compiled Wasm module and generated loader, with no native fallback.

- [ ] Separate portable lowering from Linux JIT, dynamic loading, process startup and external fallback. Emit `wasm32` objects and link selected Rust helpers with a pinned toolchain. Document setup and missing-tool diagnostics.
- [ ] Define linear-memory layout, frames, closures, allocation, roots and reclamation. Preserve checked integer overflow and exact Decimal semantics. Test string and aggregate identity, recursion, errors and memory growth.
- [ ] Generate a loader with correct MIME handling, initialization errors and explicit exports. Verify imports and exports against the ABI. Reject unsupported reachable operations before shipping.
- [ ] Compare optimized and unoptimized output, JS parity and native results. Inspect the final module for unreachable helpers, native services, duplicated MAHC payloads and debug sections. Measure the cost of each added service.

### P15.5 — Suspend and resume Mah tasks

**Requires:** P15.3–P15.4. **Complete when:** nested `.await` suspends without blocking the page and resumes with the same values, errors and cleanup behavior on both targets.

- [ ] Implement cooperative `detach`, pending and settled promises, timer callbacks and task shutdown. Lower suspension through ordinary callers, using resumable frames in Wasm and async lowering in JS. Preserve synchronous paths where no suspension occurs.
- [ ] Compare ordering with the VMs for nested calls, multiple waiters, rejected promises, `try`/`catch`, `defer`, `std:async` all/race/timeout and timer cancellation.
- [ ] Test cancellation and completion races, unhandled task errors, repeated settlement and teardown while waiting. Verify the page can process input while a timer or request is pending.

### P15.6 — DOM and browser libraries

**Requires:** P15.2–P15.5. **Complete when:** a Mah-only page creates, updates and removes interactive elements and invokes real browser services on both targets.

- [ ] Provide typed DOM creation, text, attributes, live properties, classes, styles, insertion, removal, focus, querying and events. Support listener options, synchronous `preventDefault` and explicit unsubscribe.
- [ ] Provide separate bindings for Fetch, storage, history/location, timers, animation frames and Web Animations. Expose typed errors for permission, quota, unsupported features and network failures.
- [ ] Cover request methods, headers, status, body decoding, cancellation, credentials and browser CORS restrictions. Test 4xx/5xx responses separately from transport errors.
- [ ] Verify Unicode, safe text insertion, form properties, focus preservation and callback disposal. Check that importing only DOM text operations does not ship Fetch, storage or animation code.

### P15.7 — Polyfill logical threads

**Requires:** P15.5. **Complete when:** `std:thread` jobs can run without Workers and pass the documented queue, isolation and synchronization tests.

- [ ] Implement local logical queues for `spawn`, `detach(t)`, `run`, `pending`, `close`, `join`, pool width and capacity. Yield between jobs. Document that synchronous CPU loops still block the page.
- [ ] Snapshot globals, captures and arguments at submission. Copy results and errors back, preserving aliases and cycles within each graph. Reject non-sendable handles and promises according to the thread contract.
- [ ] Coordinate local channels, semaphores and transactional refs. Test ordering, backpressure, cancellation, rollback, close while pending and join after failure against native fixtures.
- [ ] Verify local execution is selectable without Workers or shared memory. Report the execution mode and distinguish logical concurrency from parallelism.

### P15.8 — Run dedicated Workers

**Requires:** P15.7 and worker profiles from P15.1. **Complete when:** a CPU-bound Mah job runs off the page thread, returns a typed result and leaves input responsive in JS and Wasm builds.

- [ ] Start with named worker jobs and typed messages, then encode supported closures as stable code IDs plus captured environments. Use isolated instances and a versioned message protocol for requests, results, errors and cancellation.
- [ ] Preserve snapshot semantics, queue limits, job identity and cleanup. Test nested captures, cyclic data, bytes, rejected DOM handles, worker startup failure, termination and late replies. Never silently replay a failed job locally.
- [ ] Define cross-worker channel and semaphore coordination. Diagnose unsupported transactional sharing until its semantics are implemented. Keep shared memory optional; ordinary Workers must operate without cross-origin isolation.
- [ ] Load worker assets lazily and verify worker-only code stays out of the initial app bundle. Measure startup and message overhead. Confirm a checksum job runs while the main page handles clicks.

### P15.9 — Browser release gate

**Requires:** P15.1–P15.8 and P14.4. **Complete when:** the supported matrix passes in real browsers, Night Shelf renders its offline home page with native-equivalent output, and measured browser budgets are enforced.

- [ ] Run the same counter, timer, fetch, worker and error fixtures through both emitters. Compare output, event traces, DOM, cleanup and unsupported-target diagnostics.
- [ ] Pin Night Shelf and Mahtab revisions. Compare rendered content with native LLVM, documenting any intentional browser differences. Keep the HTTP listener native.
- [ ] Publish raw and compressed initial and lazy bytes, first render, interactive readiness, warm render, worker startup and memory results. Set budgets for empty, counter, fetch, worker and Night Shelf builds.
- [ ] Verify unused `std:fs`, TLS, regex, worker, reflection and animation features leave no corresponding code or glue in fixtures that do not need them. Test a deliberate regression in CI.

## P16 · Signals and UI

### P16.1 — Implement reactive state and ownership

**Requires:** P15.3 and P15.5 for development; both emitters for closure. **Complete when:** signals, derived values and effects have deterministic updates and release their subscriptions on disposal.

- [ ] Specify read tracking, equality, writes, batching, derived computation, effect order, reentrancy and cycle errors. Define tracking across async boundaries.
- [ ] Implement the core in Mah with component and child scopes. Remove obsolete dependencies when branches change. Run cleanup before re-execution and on disposal.
- [ ] Test diamonds, nested effects, conditional reads, repeated writes, thrown effects and disposal during a batch. Check no stale subscriber fires after unmount.
- [ ] Measure live scopes, callbacks and retained heap after repeated mount/unmount. Demonstrate reclamation of cyclic closures or implement a safe ownership strategy before release.

### P16.2 — Mount components and update the DOM

**Requires:** P16.1 and P15.6. **Complete when:** a component runs once per mount and a signal update changes only the bound DOM position.

- [ ] Provide Mah builders for elements, children, text bindings, attributes, properties and events. Use explicit thunks for tracked reads. Define component inputs, slots, mount and unmount.
- [ ] Implement conditional regions and keyed lists. Preserve node identity, focus and local state through insertion, removal and reorder. Define duplicate-key diagnostics.
- [ ] Test a counter with a mutation observer, a nested component and a reordered input list. Verify listener cleanup and that removed items stop reacting.

### P16.3 — Decide and implement UI markup

**Requires:** P16.2. **Complete when:** a recorded decision selects a supported authoring approach, and the same form and keyed list compile with correct reactive behavior and diagnostics.

- [ ] Compare ordinary Mah builders, HTML templates with typed holes, and scoped `view { <button on:click={increment}>Clicks: {count.get()}</button> }` syntax. Prototype the form and keyed list with builders and at least one template approach.
- [ ] Compare readability, nesting, loops, conditional rendering, component reuse, formatter stability, error locations, compile time, emitted bytes and DOM work. Record examples and reasons for the choice.
- [ ] Specify whitespace, escaping, text versus attribute/property bindings, event callbacks, dynamic children, keys and static subtree reuse. Lower dynamic reads to tracked bindings and avoid interpolating untrusted strings into HTML.
- [ ] If adding syntax, cover lexer, parser recovery, AST, resolution, types, codegen, formatter, tree-sitter and LSP. If retaining builders, document the idioms and verify type checking and completion. Test malformed markup and unsafe values.

### P16.4 — Forms and validation

**Requires:** P16.2–P16.3. **Complete when:** an accessible form handles editing, validation, submission, reset and field errors without losing user input.

- [ ] Bind text, checkbox, radio, select and file inputs using live properties. Handle composition, focus, touched/dirty state and reset. Define parsing and validation for typed values.
- [ ] Support synchronous and asynchronous validators, field and form errors, pending state and duplicate-submit protection. Expose a way to map server field errors onto controls.
- [ ] Test keyboard submission, invalid input, asynchronous races, disabled controls, reset during validation and accessible labels/error associations. Preserve input on rejected submission.

### P16.5 — Data fetching and animations

**Requires:** P16.1–P16.2 and P15.6. **Complete when:** a reactive list fetches data, handles errors and animates changes without stale results or leaked work.

- [ ] Provide resources with loading, success, error, refresh and cancellation states. Define request keys, invalidation and stale-result suppression. Test rapid query changes and unmount during a request.
- [ ] Provide element animations and enter/exit transitions using browser APIs. Define completion, interruption, reduced-motion behavior and removal after exit.
- [ ] Test overlapping requests, aborted responses, interrupted animations and disposal. Verify a static component ships neither resource nor animation helpers.

### P16.6 — Framework release gate

**Requires:** P15.9 and P16.1–P16.5. **Complete when:** a documented Mah todo app passes browser tests on both outputs, including a long-running lifecycle check.

- [ ] Demonstrate a keyed list, derived count, editable form, fetch, retry, transitions and cleanup. Verify focus, accessibility, event ordering and state after failures.
- [ ] Run repeated mount/unmount and list replacement with a fixed workload. Record live handle counts and post-collection memory trends; investigate sustained growth.
- [ ] Add framework size and interaction budgets to the P14 gate. Publish component, markup, signal, form, resource and animation examples and extension contracts.

## P17 · Multi-entry projects

### P17.1 — Extend the project manifest

**Requires:** P14.1 and P15.1. **Complete when:** a validated project can declare named app, worker and native server entries while existing manifests retain their behavior.

- [ ] Extend `mah/project/manifest.py` with named entries, source, target, profile, output and dependency references. Define defaults, configuration precedence and compatibility with `[package]` and `[target]`.
- [ ] Support building all entries and selecting one with its prerequisites. Define per-entry type checking, package resolution, capability roots and mock settings. Expose the same resolved entry graph to the LSP, including entries declared by `build.mh` once P17.3 lands. Report unknown names, incompatible dependencies, cycles and output collisions before writing files.
- [ ] Test existing single-entry projects, mixed targets, invalid paths, shared dependencies and source-located manifest diagnostics.

### P17.2 — Build and publish a consistent asset set

**Requires:** P17.1 and P15.8. **Complete when:** one build produces a server and matching app/worker assets, and a failed rebuild leaves the previous release usable.

- [ ] Build a dependency graph with deterministic ordering and isolated reachability per entry. Emit content-hashed assets and a manifest mapping logical names to loaders, Wasm, worker URLs, integrity/build IDs and public paths. Preserve canonical module IDs across chunks in one application context.
- [ ] Stage outputs, validate links, then publish the matching set atomically. Keep private maps, server files and build inputs outside public paths. Handle concurrent builds and interrupted publication.
- [ ] Test a worker-only change, a shared-source change, a failed server build and a stale browser cache. Verify the server resolves the correct asset set under a non-root URL prefix. Load two entries sharing a stateful module in one page and verify one initialization; verify the Worker gets its own instance.
- [ ] Compare independent bundles with shared chunks using total transfer and request counts. Introduce sharing only when measurements justify it.

### P17.3 — Add host-side `build.mh`

**Requires:** P17.1–P17.2. **Complete when:** a Mah build script declares the same graph as the manifest and adds a generated-source task with explicit dependencies.

- [ ] Define a host build API for entries, generated files, custom tasks, inputs, outputs and conditional configuration. Specify discovery, explicit invocation and precedence with TOML.
- [ ] Separate planning from execution. Validate the resulting graph with the same rules as the manifest. Document that host scripts execute project code and how projects opt in.
- [ ] Track task inputs, tools and relevant configuration for invalidation. Test task failure, cycles, missing outputs, stale generated files and two builds with different profiles.
- [ ] Compare equivalent TOML and script builds. Assert build-time imports and generated private data do not enter browser roots.

### P17.4 — Project workflow gate

**Requires:** P17.1–P17.3 and P16.6. **Complete when:** a fresh checkout can build, run and test the example project using documented commands and a pinned toolchain.

- [ ] Provide a project template with client, worker, shared code, native server and an optional build script. Document development, release, entry selection and troubleshooting.
- [ ] Verify clean and incremental builds, reproducible asset hashes, concurrent invocations and recovery from failure. Run both browser targets against the same server.
- [ ] Inspect public assets for server-only symbols, credentials, build code and private source maps. Verify lazy worker loading and per-entry budgets.

## P18 · Full stack

### P18.1 — Define the server-function contract

**Requires:** P17.2 and P15.6. **Complete when:** one typed declaration generates a client stub, native registration and compatible codecs without placing server implementation code in the client graph.

- [ ] Define explicit server exports, stable operation IDs, request/response schemas, versioning and typed error contracts. Start with `create_todo(input: NewTodo) -> Todo`.
- [ ] Resolve client imports to generated stubs before traversing server bodies. Require a closed schema at the boundary even in loose projects. Reject `Unknown`, closures, handles and unsupported recursive shapes.
- [ ] Encode exact Decimal values, bytes, tagged enums, structs, vectors, maps and optional fields losslessly for supported shapes. Specify missing versus null, limits and unknown fields.
- [ ] Test cross-target round trips, schema drift, duplicate IDs, malformed values and source-located errors. Inspect the client graph and final artifacts for server implementation dependencies.

### P18.2 — Implement transport and native dispatch

**Requires:** P18.1. **Complete when:** a browser Promise invokes the native function through `std:http` and distinguishes success, domain failure, transport failure and incompatible versions.

- [ ] Generate a Fetch stub and native route table. Specify methods, content types, status mapping, timeouts, cancellation, request IDs and error envelopes. Keep request context server-side.
- [ ] Limit body size and decoding depth, check operation and version, decode and validate before calling the implementation. Return safe typed errors without exposing private stack traces.
- [ ] Test unknown routes, malformed bodies, oversized inputs, offline clients, disconnects, timeouts, incompatible deployments and concurrent requests. Define when cancellation can stop work and when a mutation may already have committed.

### P18.3 — Validate and authorize mutations

**Requires:** P18.2 and P16.4. **Complete when:** invalid or unauthorized requests cannot mutate state, and a valid submission produces one committed result under retry.

- [ ] Share field rules where appropriate; always enforce validation and business constraints on the server. Return stable field paths and form-level errors. Test direct requests that bypass the client.
- [ ] Authenticate requests, authorize each operation and resource, enforce origin/CSRF protection for cookie-authenticated mutations and define credential handling. Test missing, expired and insufficient credentials.
- [ ] Define retry and idempotency semantics for mutations. Test duplicate and concurrent submissions, failure after commit, and validation failure before commit. Avoid automatic retries of non-idempotent calls.
- [ ] Verify logs and responses omit secrets and sensitive input. Test that rejected requests leave persistent state unchanged.

### P18.4 — Integrate the framework and deployment

**Requires:** P18.3, P17.4 and P16.6. **Complete when:** a deployed app serves a matching client bundle, loads data, submits a form and updates its list without a page reload.

- [ ] Connect server stubs to form state and resources. Preserve invalid input, focus the relevant field, display typed errors, prevent duplicate submits and refresh or update the list on success.
- [ ] Serve the static shell and hashed assets from the native runtime with correct MIME, cache and public-path handling. Pair server routes and client schema versions with the build manifest.
- [ ] Exercise a stale client after rolling deployment, a failed asset request, a disconnected submission and a worker running during a mutation. Verify recovery without silently repeating a write.
- [ ] Document local development, production packaging, configuration, secret boundaries and deployment rollback. Provide a working example using shared types and a native-only dependency.

### P18.5 — End-to-end release gate

**Requires:** all preceding web gates. **Complete when:** a clean checkout produces a deployable full-stack app and the complete acceptance scenario passes in the supported browser matrix with both client targets.

- [ ] Build the app, worker and server in one invocation. Start the native server, open the page, fetch the list, run a worker checksum, submit an invalid form, correct it and submit successfully. Verify one committed item, a reactive count and preserved focus.
- [ ] Repeat with the logical-thread polyfill, an unavailable Worker, a rejected session, stale schema, offline transport and a failed rebuild. Verify documented errors and recovery.
- [ ] Compare JS and Wasm user-visible behavior. Inspect shipped artifacts for forbidden dependencies and unused helpers. Publish complete initial and lazy transfer, startup, warm update, memory and server latency results against budgets.
- [ ] Verify the published instructions from a fresh environment. Close the support matrix, document known restrictions and link the acceptance evidence from the progress table.

## Follow-ups after the first release

- **Server rendering and hydration:** reuse the selected markup representation, context-aware escaping and stable markers. Verify native HTML parity, preserved form state, event attachment and safe recovery from mismatched markup.
- **Shared-memory Workers:** evaluate only if message-based coordination is insufficient. Specify secure cross-origin isolation, atomic operations, transactional refs and a tested deployment fallback.
- **Additional framework services:** routing, streaming, cache policies and richer animation/form integrations should each have an independent entry-size comparison and lifecycle tests.
