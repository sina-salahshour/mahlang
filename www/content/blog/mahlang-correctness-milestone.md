---
title: "Why Mah used to print 11 instead of 3"
date: 2026-12-26
description: "Eight correctness findings, a shared test suite for three runtimes, and a Rust experiment that reclaimed 39,932 objects per worker."
tags: [correctness, compiler, runtime]
---

What should this program print?

```mah
let x = 1
fn bump() { x = 9; 2 }
print(x + bump())
```

Mah used to print `11`. Adding zero to the left operand, as in
`(x + 0) + bump()`, made it print `3`. The difference was when the
compiler read `x`. The first version kept the address of the variable
until the addition ran. By then `bump()` had changed its value to `9`.
The second version had already saved `1` in a temporary.

Both now print `3`. That example started a [correctness milestone on GitHub](https://github.com/sina-salahshour/mahlang/blob/main/docs/_archive/Mahlang-Correctness-Roadmap.md)
that followed eight findings from the compiler through the checker, editor
and runtimes. Each has a named regression test.

## What a program remembers

Mah evaluates operands from left to right. A call keeps the selected
function and each argument as it evaluates them. A collection literal
keeps each entry in source order. Saving a vector keeps its identity:
reassigning the variable cannot replace the saved vector, but a mutation
through another reference is still visible.

The same distinction matters for cleanup. This function now returns `1`:

```mah
fn example() {
    let x = 1
    defer { x = 2 }
    return x
}
print(example())
```

The deferred block still changes `x`. The return value is already saved.
Block results and `break` values follow the same rule. A failed match guard
can still mutate the subject, but later arms match the original object.
For indexed assignment, Mah evaluates the right side first, then the
receiver and key, once each.

There was a cost to retaining those values. Across 39 top-level examples,
with optimization enabled, the evaluation fixes increased total instruction
count by **3.75%**, frame slots by **4.58%** and encoded bytecode size by
**2.98%**. Those are size measurements, not execution times. Recompile old
bytecode to get the new evaluation order.

## What the checker can now see

`box[0]` and `Index.index(box, 0)` used to give different answers to the
checker. Bracket syntax could hide a wrong key type or drop an error the
method declared. Reads and writes now use the same trait rules as qualified
calls, including generic arguments and declared errors. The checker and
code generator share the operation and operand order.

The checker also warns about missing match cases and unreachable arms.
With [strict nullability](/docs/types), a lookup that can miss has a nullable
type. The new lazy operators let you test a value before using it:

```mah
fn nonempty(s: String?) -> Bool { s != none && s.len() > 0 }
print(nonempty(none), nonempty("Mah"))
```

This prints `false true`. The checker knows `s` is present on the right of
`&&`. The existing `&` and `|` still evaluate both sides. Precedence stays
compatible: `2 + 3 % 4` gives `1`, and `2 + (3 % 4)` gives `5`.

Other fixes show up in diagnostics. `print(²)` now points to the offending
character, while `print(۱۲۳)` prints `123`. Invalid Unicode escapes have
source spans in the editor. The website and Tree-sitter highlighter now
recognize the lazy operators as single tokens.

## Numbers and errors across runtimes

Negating a 29-digit literal twice used to change its final digit. Changing
the sign now preserves every digit. Arithmetic still rounds to 28 significant
digits. Invalid powers also have Mah messages: `0 ** 0` reports
`Undefined operation: 0 ** 0`, and a negative base with a fractional exponent
reports the domain restriction. The Rust VM and LLVM share these diagnostics.

The [conformance fixtures](https://github.com/sina-salahshour/mahlang/blob/main/tests/conformance/cases.json)
specify expected output, status and errors independently of the runtimes.
That matters when all three agree on the same wrong answer. The harness
also generates 40 bounded arithmetic programs from seed `0xC0FFEE`, checks
their results against a separate calculation and verifies formatting and
bytecode round trips.

| Check | Result |
| --- | --- |
| Full Python suite | 1,970 passed |
| Full suite with the Rust VM | 1,970 passed |
| LLVM smoke suite | 97 passed |
| Named compiler diagnostics | 3 passed |
| Named runtime fixtures, Python and Rust | 10 passed on each |
| Named runtime fixtures, direct LLVM | 7 passed, 3 skipped because they require fallback |

The two reference suites run the same tests with different VMs. The named
fixtures are a smaller set, not additional totals. You can reproduce the
report from a checkout with `python3 -m tests.conformance_report`.

## Printing a cycle and reclaiming it

```mah
let v = []
v.push(v)
let child = [1]
print(v, [child, child])
```

All three runtimes now print `[<cycle>] [[1], [1]]`. They track the current
path through the value, so a shared child still prints twice. Structural
display stops beyond 64 nested values or 1 MiB of UTF-8 per value. JSON
rejects cycles instead of writing a marker into the data.

Printing a cycle safely leaves a separate question: what happens when the
program drops its last reference? In the Rust VM, two containers can keep
each other alive. An opt-in prototype checks for unreachable cycles among
literal vectors and maps after every 1,024 allocations.

In the [two-worker experiment](https://github.com/sina-salahshour/mahlang/blob/main/docs/VM_MEMORY.md),
each worker made 20,000 vector–map cycles and kept a live cycle in a closure.
Both workers returned the expected values. Each reclaimed **39,932 of
40,000** discarded objects in 39 passes. Across two batches of three runs,
median peak resident memory fell from about **40 MiB to 7.5 MiB**. The
longest observed pause was **814 microseconds**.

Those measurements describe one workload. The collector is still opt-in,
and cycles through frames and closures remain outside its scope. The next
decision is how much memory and pause time to budget for a release.
