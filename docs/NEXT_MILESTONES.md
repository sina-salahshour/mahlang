# Next milestones

The [performance roadmap](PERFORMANCE_ROADMAP.md) tracks current optimization
work. The [LLVM completeness checklist](MILESTONE_P13_LLVM_RUNTIME_COMPLETENESS.md)
tracks P13, including the Mahtab and Night Shelf application benchmark.
[P14](PERFORMANCE_ROADMAP.md#p14-tree-shaking-and-lean-aot-bundles) covers
tree shaking and selective AOT linking.
[P15](PERFORMANCE_ROADMAP.md#p15-browser-webassembly) adds a browser
WebAssembly target after the native LLVM work, using Night Shelf's offline
renderer as the first application benchmark.

The following topics carry forward the remaining work from the
[earlier milestone audit](_archive/NEXT_PHASES.md#milestone-audit).

| Area | Follow-ups |
|---|---|
| Language and tooling | Collection patterns, runtime type tests and narrowing, and rename for resolved field accesses. |
| Errors and reflection | Error types for iterator and formatting adapters, written Promise error parameters, and remaining decorator and hook forms. [Errors](ERRORS.md) · [Reflection follow-ups](REFLECTION.md#not-in-scope-later) |
| Packages | Dependency editing commands, additional sources, version solving and registries, shared cache, and signature verification. [Package guide](PACKAGES.md#out-of-scope) |
| HTTP | HTTP/2, streaming bodies, upgrades and WebSockets, response compression, and server TLS extensions. [HTTP follow-ups](_archive/contracts/M42_http_server.md#7-deferred-and-what-the-framework-repository-gets) |
| Threads and transactions | Channel and semaphore extensions, stronger deadlock detection, nested rollback, diagnostics, and scheduler improvements. [Thread and transaction follow-ups](_archive/NEXT_PHASES.md#optional-multithreading-for-detached-expressions) |

Mahtab and Night Shelf track their own feature work alongside the Mahlang
benchmark. [Mahtab repository](https://github.com/sina-salahshour/mahtab) ·
[Night Shelf repository](https://github.com/sina-salahshour/demo-mahtab)
