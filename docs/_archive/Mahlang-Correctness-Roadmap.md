# Mah language correctness and stability roadmap

**Proposed milestone series · 21 December 2026 · [Reviewed revision 2fd9b45](https://github.com/sina-salahshour/mahlang/tree/2fd9b45171135ef92db9f19b72a3518895cf6ad4)**

Start with two compiler changes. Capture values before later expressions can reassign their variables, then give indexing the same type and error analysis as method calls. Together these address five of the eight reported bugs. Neither requires a new bytecode format or a full compiler rewrite.

## Evidence and scope

The review ran `make test` on the Python implementation and exercised additional programs through the compiler, bytecode, interpreter, checker and CLI. The runner reported **1,905 tests run, one error and two skips in 127.183 seconds**. One skip occurred at class setup, so the counts do not establish an exact number of passing test methods. The website highlighter test errored. The Rust suite and a standalone executable test were skipped because the native VM was unavailable. Rust and LLVM execution remain unverified.

“Observed” below refers to that revision. Expected outputs describe the proposed contract where the language leaves behavior open. Unchecked boxes are future work. Examples under different scenarios run in fresh programs unless stated otherwise.

| Step | Scope | Priority | Dependency | Rough effort |
|---|---|---|---|---|
| 0 | Restore the test baseline and record semantics | P1 | None | 1–2 days |
| 1 | Operand, return and match evaluation | P0 | Proposed ordering rules | 3–6 days |
| 2 | Index traits and checked errors | P0 | Independent of step 1 | 3–6 days |
| 3 | Source diagnostics and runtime errors | P1 | None | 1–2 days for frontend, then backend parity |
| 4 | Match coverage and strict nullability | P1/P2 | Checker work in step 2 | 3–6 days plus 1–3 weeks |
| 5 | Logical operators and precedence | P1 | Ordering rules and compatibility decision | 2–4 days for short-circuiting, plus migration |
| 6 | Numeric precision and error semantics | P2 | Diagnostic contract | 1–3 weeks |
| 7 | Cross-backend conformance | P2 | Start fixtures during step 0 | 1–2 weeks for harness |
| 8 | Semantic lowering and shared specifications | P3 | Regression suite | 3–6 weeks for HIR |
| 9 | Cycle handling and memory management | P3 | Runtime measurements | 4–10 weeks for collector work |

Estimates assume one developer familiar with Mah. They exclude release stabilization and downstream migrations. Steps 4–6 contain language proposals that need a compatibility decision. Ship steps 1–3 independently.

## Step 0 — Restore a trustworthy baseline

### BUG-08 · Website syntax highlighting · Medium

**Observed.** [The grammar test](https://github.com/sina-salahshour/mahlang/blob/2fd9b45171135ef92db9f19b72a3518895cf6ad4/tests/test_editor_grammars.py#L85-L93) opens the removed `www/src/lib/markdown/highlight-mah.ts` file. The [current Shiki grammar](https://github.com/sina-salahshour/mahlang/blob/2fd9b45171135ef92db9f19b72a3518895cf6ad4/www/src/content/mdx/shiki.ts#L48-L53) omits `atomic` and `retry`. Changing only the path would leave a test that looks for the obsolete `const KEYWORDS` representation.

1. Add the missing keywords to the active grammar. Check `catch`, `throws` and the remaining lexer tokens against their intended highlighting categories.
2. Exercise Shiki on a fixture containing `atomic`, `retry`, `lock`, `shared`, quoted words, comments and identifiers such as `retrying`. Assert token scopes. Keep `lock` and `shared` out of the keyword category per the existing test.
3. Keep the Python suite dependency-free. Check a shared data file in Python and test actual tokenization in website CI. Until then, make the Python test inspect the active keyword pattern.
4. Save the original failures from steps 1–3 as named test cases. Land each failing regression alongside its fix.

```bash
python3 -m unittest tests.test_editor_grammars -v
make test
```

- [x] The website test exercises the active grammar and catches deletion of either keyword.
- [x] `make test` passed all 1,909 tests with no skips, including Rust VM example parity. The separate LLVM suite remains pending.

### Proposed evaluation contract

The [language reference](../../mah/project/templates/docs/mah-language.md#evaluation-order)
documents the evaluation rules implemented in Step 1.

- Read operands and collection entries left to right. In a map, read the key before its value.
- Evaluate a callee or method receiver once before evaluating its arguments. Evaluate arguments in source order, including spreads and keywords. Bind parameters after evaluation.
- Evaluate the subject of a match once. Failed guards keep their side effects.
- Capture return, block and value-bearing break results before cleanup. Deferred closures still observe live captured variables. Retain the existing rules for errors thrown during cleanup.
- Specify assignment order separately. The current [store path](https://github.com/sina-salahshour/mahlang/blob/2fd9b45171135ef92db9f19b72a3518895cf6ad4/mah/compiler/codegen.py#L961-L990) receives an RHS address before generating the target. For compatibility, evaluate the RHS and retain its value, then evaluate the target receiver and key once in order, then store. Confirm with a trace test before standardizing this choice.
- Capturing a reference preserves identity. Rebinding a variable and mutating the object it points to have different effects.

The [index assignment trace test](../../tests/test_collections.py#L124) already
checks the order of right-hand side, receiver and key evaluation. A separate
baseline trace showed that when the receiver reassigns the variable used as
a bare right-hand side, the store uses the new value. The correction should
preserve the order and store the original value.

## Step 1 — Preserve values across side effects

### BUG-01 · Earlier operands change after later calls · Critical

```mah
let x = 1
fn bump() { x = 9 2 }
fn first(a, b) { a }
print(x + bump())
```

Replace the last line for each case. Reset `x` between runs.

| Expression | Observed | Required |
|---|---|---|
| `x + bump()` | `11` | `3` |
| `(x + 0) + bump()` | `3` | `3` |
| `[x, bump()]` | `[9, 2]` | `[1, 2]` |
| `[x: bump()]` | `[9: 2]` | `[1: 2]` |
| `first(x, bump())` | `9` | `1` |

[Identifier and binary lowering](https://github.com/sina-salahshour/mahlang/blob/2fd9b45171135ef92db9f19b72a3518895cf6ad4/mah/compiler/codegen.py#L1380-L1400) returns a storage address for a variable. The emitted binary instruction reads that location after code for the right operand has run. Adding zero forces a temporary, explaining the inconsistent result. [Ordinary calls](https://github.com/sina-salahshour/mahlang/blob/2fd9b45171135ef92db9f19b72a3518895cf6ad4/mah/compiler/codegen.py#L1801-L1818) retain argument addresses in the same way.

**Additional reproduced case.** The callee itself can change while arguments evaluate.

```mah
let f = fn(a) { 1 }
fn swap() { f = fn(a) { 2 } 0 }
print(f(swap()))
```

Observed `2`. The proposed contract selects the original function and prints `1`. The checker separately flags the unannotated parameter in this example.

### BUG-02 · Cleanup rewrites a pending return · Critical

```mah
fn example() {
    let x = 1
    defer { x = 2 }
    return x
}
print(example())
```

Observed `2`. Expected `1`. Replacing `return x` with the tail expression `x` produces the same defect. Both [explicit returns](https://github.com/sina-salahshour/mahlang/blob/2fd9b45171135ef92db9f19b72a3518895cf6ad4/mah/compiler/codegen.py#L1324-L1340) and [block tails](https://github.com/sina-salahshour/mahlang/blob/2fd9b45171135ef92db9f19b72a3518895cf6ad4/mah/compiler/codegen.py#L782-L812) keep an address across cleanup. Fixing only the return instruction misses implicit returns.

### BUG-03 · A failed guard changes the subject · High

```mah
let x = 1
fn guard() { x = 2 false }
print(match x {
    1 if guard() => { 0 }
    1 => { 1 }
    2 => { 2 }
})
print(x)
```

The match produced `2` in the review. The proposed two-line regression should print `1` then `2`. The second assertion ensures the guard's side effect survives. [Match lowering](https://github.com/sina-salahshour/mahlang/blob/2fd9b45171135ef92db9f19b72a3518895cf6ad4/mah/compiler/codegen.py#L1147-L1158) currently reuses the subject address.

### Implementation sequence

1. Distinguish an assignable location from a stable expression result. Track constants, private temporaries and mutable slots explicitly. Keep assignment destinations and closure captures as locations.
2. Introduce a helper that copies a value when its source may change before consumption. Begin conservatively at identified boundaries. Optimize only after measuring instruction and frame growth.

```python
# Illustrative codegen pseudocode. The classification helper is proposed.
def capture_value(self, expr):
    source = self.gen_expr(expr)
    if self.is_stable_operand(source):
        return source
    saved = self._temp()
    self.buf.emit(("=", source, None, saved))
    return saved
```

3. Call the helper immediately after evaluating each operand that must survive later evaluation. Copying all addresses after generating all operands is too late.
4. Audit print options, calls, method receivers, spread calls, detached calls, native calls, struct fields, vectors, maps and index targets. Include side effects from hooks and decorators.
5. For cleanup, capture the result before the first unwind instruction. Inspect [break lowering](https://github.com/sina-salahshour/mahlang/blob/2fd9b45171135ef92db9f19b72a3518895cf6ad4/mah/compiler/codegen.py#L1286-L1303) for existing copies and avoid redundant moves. Capture the subject once before emitting match arms.
6. Disassemble representative programs and compare temporary counts with the baseline. Retain the existing bytecode instruction set if ordinary moves suffice.

**Completion checks**

- [x] Every row above passes through encoded and decoded bytecode.
- [x] Rebinding a vector variable in a later argument preserves the earlier reference. Mutating the same vector through another alias remains visible.
- [x] Nested defers preserve LIFO order. A deferred throw still follows the documented error-unwind rules.
- [x] A guard executes once. A later arm can see object mutations without rereading a rebound subject variable.
- [x] Measured code size and frame use across all 39 top-level examples. With optimization enabled, total instructions rose 3.75%, total frame slots rose 4.58%, and encoded size rose 2.98%. The largest unoptimized example emitted 15,436 instructions against the 1,000,000-instruction compiler limit.

The [evaluation regression suite](../../tests/test_evaluation.py) passed on Python
and Rust. Through the LLVM launcher, 19 programs ran directly and eight
used the Rust fallback. The Python regressions also passed with bytecode
optimization disabled.

## Step 2 — Check index operations as trait calls

### BUG-04 · Index syntax bypasses type checks · Critical

```mah
struct P { x: Number }
impl Index for P {
    fn index(self, k: Number) -> Number { self.x + k }
}
let p = P { x: 1 }
let a: String = p[2]
print(a)
```

The checker accepted the program and execution printed `3`. Replacing `p[2]` with `p.index(2)` correctly reported a Number/String mismatch. In a separate program without either trait, `print(p[0])` and `p[0] = 2` each passed explicit checking and then failed at runtime.

[Read checking](https://github.com/sina-salahshour/mahlang/blob/2fd9b45171135ef92db9f19b72a3518895cf6ad4/mah/compiler/typecheck.py#L1803-L1830) falls back to an unchecked type. [Write checking](https://github.com/sina-salahshour/mahlang/blob/2fd9b45171135ef92db9f19b72a3518895cf6ad4/mah/compiler/typecheck.py#L1375-L1405) lacks equivalent validation for concrete user types.

### BUG-05 · Index syntax drops declared errors · High

```mah
enum E { Bad }
impl Error for E {}
struct P {}
impl Index for P {
    fn index(self, k: Number) -> Number throws E { throw E.Bad }
}
fn read(p: P) -> Number { p[0] }
print(read(P {}))
```

| Body | Inferred signature | Checker result |
|---|---|---|
| `p[0]` | `fn(P) -> Number` | No diagnostic |
| `p.index(0)` | `fn(P) -> Number throws E` | Unhandled E |

Both executions raised `E.Bad`. Only the explicit method call warned the caller.

### Implementation sequence

1. Extract a checker entry point for an already-checked receiver and arguments, a required trait, a method name and a source span. Reuse method lookup, generic substitution, argument constraints, return inference and error accumulation.
2. Preserve specialized vector, string, bytes, map and slice rules. Resolve user reads through `Index.index` and writes through `IndexAssign.index_assign`. Require the trait even if an unrelated method has the same spelling.
3. Diagnose missing implementations for concrete types at the brackets. For a type parameter, use its bounds. For an unresolved variable, defer the constraint until inference finishes.
4. Add the resolved method's errors to the active error accumulator exactly once. Preserve catch filtering and source spans. Check expressions in the specified runtime order without visiting them twice.
5. Compare inferred types, editor hover and diagnostic locations for both spellings. Keep code generation independent of optional type-checking results.

**Completion checks**

- [x] Wrong key, value and result types are rejected. Missing read and write traits produce separate actionable messages.
- [x] Both spellings infer the same errors. A matching catch removes the handled error, including for throwing writes.
- [x] Generic index implementations specialize correctly. Built-in slices, negative indices and missing-key behavior remain compatible.
- [x] The collection, type-checker and hover suites pass. Explicit CLI probes confirm errors on brackets and qualified method names, with type mismatches pointing to the offending operand.

The checker defers index resolution for inference variables and preserves
the operation's error scope until the receiver type is known. A generic
index bound supplies operand and result types. Its concrete implementation's
error set remains unknown in the generic body.

## Step 3 — Turn host exceptions into Mah diagnostics

### BUG-06 · Numeric characters crash the diagnostic path · Medium

```mah
print(²)
```

The [lexer](https://github.com/sina-salahshour/mahlang/blob/2fd9b45171135ef92db9f19b72a3518895cf6ad4/mah/compiler/lexer.py#L260-L270) accepts characters classified by Python's `isdigit()`. The [parser](https://github.com/sina-salahshour/mahlang/blob/2fd9b45171135ef92db9f19b72a3518895cf6ad4/mah/compiler/parser.py#L2040-L2048) attempts decimal conversion. Superscript two triggers `decimal.InvalidOperation`. The [CLI](https://github.com/sina-salahshour/mahlang/blob/2fd9b45171135ef92db9f19b72a3518895cf6ad4/mah/cli/main.py#L609-L621) then treats a list-valued exception argument as text, causing a second `TypeError`.

1. Adopt Unicode decimal digits for literals to preserve existing Persian digit support. Use `isdecimal()` for the first digit, continuation and fractional lookahead. Handle invalid characters through normal lexer recovery.
2. Centralize conversion for expression literals, negative patterns and range endpoints. Translate conversion failures to diagnostics carrying the original token span.
3. Pass typed diagnostics to the CLI and LSP. For unexpected exceptions use a safe string representation and preserve the original cause in debug output. Avoid extracting positions by parsing arbitrary exception text.
4. Decide whether string-to-number conversion accepts the same digits. Keep JSON's numeric grammar independent.

- [x] `print(²)` identifies the offending character and exits unsuccessfully without a Python exception. `print(۱۲۳)` still prints `123`.
- [x] The language server reports malformed fractions and non-decimal digit characters inside a number. The parser retains subsequent valid statements.

### BUG-07 · Invalid Unicode reaches host decoding or encoding · Medium

| Mah input | Observed |
|---|---|
| `print("\uD83D\uDE00")` | UnicodeEncodeError during UTF-8 conversion |
| `print("\U00110000")` | UnicodeDecodeError during escape decoding |

[Literal decoding](https://github.com/sina-salahshour/mahlang/blob/2fd9b45171135ef92db9f19b72a3518895cf6ad4/mah/compiler/parser.py#L88-L99) delegates escapes to a host codec. Define portable source semantics at this boundary.

1. Inventory accepted escapes and preserve documented behavior for quotes, backslashes, newlines, tabs, hex escapes and raw Unicode.
2. Decode with source offsets. Reject values above `0x10FFFF` and isolated surrogate code points. Proposed compatibility rule: combine adjacent valid high/low surrogate escapes into one scalar. An alternative is to reject all surrogate escapes with a clear suggestion.
3. Consider `\u{1F600}` as a later scalar escape. Keep it separate from the diagnostic fix.
4. Apply the same decoder to all literal contexts. Ensure the formatter preserves meaning and the bytecode encoder receives valid Unicode.

- [x] Raw `😀`, `\U0001F600`, and `\uD83D\uDE00` round-trip identically and each have length one.
- [x] Lone surrogates, truncated escapes, and out-of-range scalars report the exact escape span in the language server, including next to Persian text and emoji.

Source literals use Unicode decimal digits. String-to-number conversion
retains its ASCII grammar, and JSON retains its own grammar.

## Step 4 — Make incomplete matches and absent values visible

These are documented limitations or new design proposals. Start with warnings and opt-in checks.

### 4A. Exhaustiveness and unreachable patterns

```mah
enum E { A, B }
fn f(e: E) -> Number {
    match e { E.A => { 1 } }
}
print(f(E.B))
```

Explicit checking accepted this example. Execution failed because no arm matched. [The current checker](https://github.com/sina-salahshour/mahlang/blob/2fd9b45171135ef92db9f19b72a3518895cf6ad4/mah/compiler/typecheck.py#L1863-L1875) checks the arms and joins their types.

1. For Bool, enum and Option subjects, enumerate known constructors. Track uncovered constructors while checking arms in source order.
2. Count a constructor as fully covered only when its payload pattern covers every possible payload. A guard may fail, so ignore guarded arms for coverage unless the guard is provably true.
3. Treat unconditional wildcard and binding patterns as covering all remaining cases. Warn on duplicates and unreachable arms. For open domains suggest a fallback without claiming to have proved completeness.
4. Start with simple patterns. Extend to nested patterns using a pattern matrix that produces an example missing value. Retain the runtime fallback for dynamically typed inputs.
5. Offer an LSP action to insert missing branches. Show missing cases by name, such as `E.B`.

- [x] Missing variants, duplicate cases, guarded wildcards, nested payloads, and complete Bool and Option matches have dedicated tests.
- [x] Adding an enum variant produces a warning in the checker. The language server can insert the missing branches.

### 4B. Strict nullability

```mah
let numbers: Vector<Number> = [1]
let n: Number = numbers[3]
print(n + 1)
```

Explicit checking reported no errors. Arithmetic failed on an Option at runtime. A second verified case, `fn f(x: Number) -> Number { if x > 0 { return 1 } }`, returns `none` for zero. [The current design](https://github.com/sina-salahshour/mahlang/blob/2fd9b45171135ef92db9f19b72a3518895cf6ad4/docs/TYPES.md#L160-L183) deliberately allows this.

**Compatibility decision.** Successful lookups currently yield bare values. Changing their static type to `Option<T>` while continuing to return bare values would make `some(v)` patterns unreliable. Enabling a checker option must never silently wrap runtime results.

| Operation | Existing success type | Proposed strict result |
|---|---|---|
| Vector element or pop | T | T? |
| Map lookup | V | V? |
| String element | String | String? |
| Bytes element | Number | Number? |
| Valid slice | Corresponding collection | Preserve existing slice type |

1. Prefer a static nullable type `T?` meaning a bare `T` or `none`. Preserve the existing tagged `Option<T>` for APIs that explicitly construct `some`. Alternatively, introduce new tagged lookup APIs and make `T?` sugar for Option only if their runtime representations agree.
2. Reject assignment of `none` or a nullable result to a non-nullable target in an opt-in strict mode. Check missing returns and implicit fallthrough too.
3. Narrow after a successful absence check. Invalidate narrowing after reassignment or a call that can mutate a captured variable. Recommend binding unstable lookups to locals.
4. Supply explicit safe lookup helpers for cases where a missing map key and a stored `none` must be distinguished. Document migration examples for the standard library.
5. Run the existing examples in compatibility mode and publish strict diagnostics before changing defaults.

- [x] Opt-in `strict_nullability` catches both examples. Valid programs produce identical bytecode with the option enabled or disabled.
- [x] Tests distinguish missing entries through `Map.has`, present `none`, tagged `some`, and nested nullable values.

### 4C. Separate unknown types from missing checker support

Use distinct internal states for an open inference variable, a value requiring narrowing (`Unknown`), unreachable control flow (`Never`) and recovery after a reported error. Require type inference, narrowing or a diagnostic where an operation needs a type the checker cannot establish.

- [x] Explicit checking reports unsupported analysis at unresolved calls, spreads, and iteration sites.
- [x] Explicit checking requires narrowing before using `Unknown` in operations that need a concrete type. Runtime type guards and match patterns can supply that type.
- [x] Recovery types suppress cascading diagnostics and preserve independent errors on later statements.

## Step 5 — Make logical evaluation and precedence predictable

### 5A. Short-circuiting

```mah
print(false & (1 / 0 > 0))
```

This currently raises division by zero, consistent with the [reference](https://github.com/sina-salahshour/mahlang/blob/2fd9b45171135ef92db9f19b72a3518895cf6ad4/mah/project/templates/docs/mah-language.md#L61-L81). Preserve eager `&` and `|` for compatibility. Add a lazy pair. The implementation uses `&&` and `||` to avoid reserving the existing identifiers `and` and `or`. A `not` alias for `!` is optional.

1. Define whether operands follow Mah truthiness. Recommend the existing truthiness rules with a Bool result, consistent with eager logic.
2. Lower the left operand once. Branch around the right operand when the result is determined. Assign a Bool to a shared result temporary on every path.
3. Check both operands statically. Keep possible RHS errors in the inferred error set unless reachability analysis proves the RHS unreachable.
4. Update formatter, syntax highlighting, completion and reference examples together.

- [x] False-and and true-or skip an RHS that increments a counter. The other paths call it exactly once.
- [x] Existing eager operators retain side effects.
- [x] Add a nullable receiver guard using the strict-nullability narrowing behavior.

### 5B. Operator precedence

Use `2 + 3 % 4` as the migration example. Current grouping gives `(2 + 3) % 4 = 1`. Conventional grouping gives `2 + (3 % 4) = 5`. The earlier example `1 + 6 % 4` gives 3 under both rules and cannot detect the difference. There is no source-language version boundary, so retain the current grouping and document explicit parentheses for conventional arithmetic.

**Proposed order, tightest first**

| Group | Operators |
|---|---|
| Postfix | Calls, indexing, member access |
| Power | `**` right-associative |
| Unary | `-`, `!` |
| Multiplication | `*`, `/`, `//`, `%` |
| Addition | `+`, `-` |
| Ordering | `<`, `<=`, `>`, `>=` |
| Equality | `==`, `!=` |
| Existing eager logic | Keep `&` and `|` together for compatibility |
| Lazy conjunction | `and` |
| Lazy disjunction | `or` |
| Range | `..`, `..=` non-chainable |

1. Add parser and formatter golden tests for mixed operators. Include `-2 ** 2`, chained powers, mixed comparisons and ranges.
2. Warn on expressions that change grouping. Provide a rewrite that adds parentheses preserving the old parse tree. Keep the formatter from removing those parentheses.
3. Change existing precedence only at a versioned language boundary. If no versioning exists, retain current grouping and recommend explicit parentheses.

- [x] Existing grouping remains unchanged; runtime and formatter regressions distinguish `2 + 3 % 4` (1) from `2 + (3 % 4)` (5).

## Step 6 — Specify numeric precision and portable errors

### 6A. Double negation rounds an exact literal

```mah
let n = 12345678901234567890123456789
print(-(-n) == n)
print(-(-n))
```

Observed `false` and `12345678901234567890123456790`. Literals retain more than 28 digits, while negation applies decimal context rounding. [Rust negation](https://github.com/sina-salahshour/mahlang/blob/2fd9b45171135ef92db9f19b72a3518895cf6ad4/runtime/src/decimal.rs#L587-L594) deliberately follows this rule. Native execution was not verified.

1. Literal values are exact when constructed. Unary sign changes are exact; arithmetic retains its existing 28-significant-digit rounding. Documented in the format and language references.
2. For exact negation use a context-independent sign operation in Python and the corresponding coefficient-preserving change in Rust. Define zero formatting and verify equality, hashing and map lookup.
3. Test 27-, 28- and 29-digit operands, ties, negative values, scientific input from string conversion and round-trips through bytecode and JSON.
4. Evaluate the longer-term numeric model separately.

- [x] Python and Rust preserve 27-, 28-, and 29-digit operands across double negation. Regression coverage also verifies numeric map lookup after sign changes.

| Model | Benefit | Cost |
|---|---|---|
| Current decimal with clarified boundaries | Small migration | Finite arithmetic precision |
| Unified Number with exact integers | Preserves integer arithmetic | Promotion rules and runtime complexity |
| Separate Int, Float and Decimal | Explicit precision choices | Language and library migration |
| Configurable arbitrary-precision decimal | Flexible precision | Resource management and context propagation |

Prefer exact integers under the existing Number API if benchmarks and interoperability permit. Separate numeric types deserve their own proposal.

### 6B. Backend-independent runtime failures

```mah
print(try { 0 ** 0 } catch { e: RuntimeError => { e.message } })
```

Both this expression and `(-1) ** 0.5` exposed `[<class 'decimal.InvalidOperation'>]`. Decide the mathematical domain policy for zero to zero explicitly. If retained as an error, report “Undefined operation: 0 ** 0”. For a negative base with a fractional exponent outside the supported real domain, explain the domain restriction.

1. Specify stable Mah error categories, payloads and source spans. Map host decimal exceptions at the VM boundary. Preserve catchability and cleanup.
2. Centralize user-visible wording. Remove dependence on Python exception representations in native compatibility tests.
3. Test caught and uncaught failures, overflow, zero divisors and invalid powers. Compare categories and positions across VMs.

- [x] Exact negation holds for 27-, 28-, and 29-digit inputs on Python and Rust. Invalid powers and overflow have matching catchable messages; uncaught diagnostics contain no Decimal host class names.

## Step 7 — Build a conformance suite across backends

The [test helpers](https://github.com/sina-salahshour/mahlang/blob/2fd9b45171135ef92db9f19b72a3518895cf6ad4/tests/support.py) already exercise bytecode encoding and decoding. Extend that investment with small, deterministic interaction tests.

1. Store a source fixture, expected stdout, exit status, diagnostic category, location and relevant side effects for every regression. Preserve the smallest failing case. Separate compile-time expectations from runtime expectations.
2. Run `make test` on each change. In a native-enabled job build the Rust runtime and run `make test-rust`. Add an LLVM job using the repository's supported target configuration. Record the compiler revision, runtime revision and platform. Flag unavailable jobs as unverified.
3. Compile once per target configuration. Run the same portable artifact where supported. Compare each backend against a written expectation as well as against its peers. A shared compiler bug can make all three agree on the wrong answer.
4. Generate bounded, well-typed programs with a fixed seed. Reduce disagreements by removing unrelated statements and simplifying expressions. Commit minimized failures with seed and execution details.
5. Keep clocks, network access and randomness out of deterministic tests. For concurrency compare required event ordering and allowed outcomes.

| Interaction | Property to preserve |
|---|---|
| Closures × calls and literals | Earlier values survive rebinding |
| Defer × return and throw | Captured result and cleanup order |
| Guards × mutation | Subject evaluated once |
| Indexing × generics and errors | Equivalent type, effects and diagnostics |
| Unicode × formatter and bytecode | Identical decoded scalar sequence |
| Decimal × unary operators | Exact sign changes under the proposed contract |
| Cycles × formatting | Bounded output and preserved aliases |

Additional properties for generated tests include formatter idempotence, program behavior before and after formatting, and semantic equivalence after bytecode encode/decode. Restrict `x + 0 == x` and `x * 1 == x` to values exactly representable in the chosen arithmetic context. Exclude programs that intentionally observe formatting or source locations from output-equivalence checks.

Initial harness slice: `tests/conformance/cases.json` records evaluation,
defer/return, numeric-error, and parser-diagnostic fixtures with written
expectations. `tests/test_conformance.py` runs the same fixtures on Python
and Rust through the normal `make test` and `make test-rust` paths. LLVM
execution without fallback is wired for seven fixtures through
`runtime-llvm/tests/smoke.py`. The conformance test also generates 40
bounded integer programs with seed `0xC0FFEE`, checks them against an
independent arithmetic oracle, and verifies format idempotence and behavior
before and after formatting. Failed properties reduce the expression while
preserving the failure category. The fixtures cover guard rebinding, cleanup
throws, generic indexing, Unicode scalar sequences and cyclic display.
`python3 -m tests.conformance_report` compiles runtime fixtures
once and publishes counts by backend with revision and platform in CI.
LLVM runs directly when the required library is available; unsupported
fixtures are counted as skips and missing binaries are reported as unverified.

The original findings are covered by these named regressions:

| Finding | Test |
| --- | --- |
| BUG-01 | `test_evaluation.EvaluationOrderTests.test_operands_are_saved_before_later_arguments` |
| BUG-02 | `test_evaluation.EvaluationOrderTests.test_return_and_block_results_survive_defer` |
| BUG-03 | `test_evaluation.EvaluationOrderTests.test_failed_guard_cannot_replace_the_match_subject` |
| BUG-04 | `test_typecheck.IndexTraitTests.test_generic_index_impl_specializes_for_reads_and_writes` |
| BUG-05 | `test_typecheck.IndexTraitTests.test_all_spellings_accumulate_the_selected_methods_errors` |
| BUG-06 | `test_source_literals.DecimalLiteralTests.test_non_decimal_digit_diagnostics_and_recovery` |
| BUG-07 | `test_source_literals.UnicodeLiteralTests.test_errors_highlight_escape_spans_in_utf16` |
| BUG-08 | `test_editor_grammars.WebsiteHighlighterTests.test_keyword_patterns_highlight_atomic_and_retry` and `www/src/content/__tests__/shiki.test.ts` |

- [x] Every original bug has a named regression or tooling test. CI publishes per-backend pass, fail and skip counts.
- [x] A deliberately incorrect expected value fails the harness even when every VM agrees.

## Step 8 — Reduce duplicated semantic rules

### 8A. Introduce a high-level intermediate representation incrementally

Retain the handwritten parser, source AST for tooling, optional checker and portable low-level bytecode. Introduce a shared semantic representation only where duplication has caused real drift.

1. Pilot index reads and writes. Store operation kind, required trait, receiver, arguments, source span and evaluation order. Retain the original syntax for diagnostics.
2. Let the checker derive constraints and error effects from the operation. Let codegen lower the same operation without depending on inferred annotations.
3. Extend the pilot to method calls, operator dispatch, iteration and scope cleanup after comparing diagnostics and generated instructions. Model locations, reads, calls and cleanup boundaries explicitly.
4. Migrate one operation family at a time. Compare old and new results on the corpus. Remove duplicate paths after parity.

`mah/compiler/index_ops.py` retains the source syntax and defines the
trait, method and operand order for bracket reads and writes. The checker
and codegen evaluate through the same operation and receive results in call
order. Codegen remains independent of checker output. Bytecode matched the
previous implementation on 39 examples and four index programs; diagnostics
and inferred types also matched on the four index programs. Broader operation
families were migrated separately. `MethodCall.dynamic_operands()` shares receiver
selection across the checker and ordinary, detached and spread lowering.
Bytecode matched on the same examples and six method-call programs; the six
also retained their checker results.
`Binary.dispatch()` shares the eager operation and short-circuit result
between checking and lowering. Four eager and lazy operator programs
matched the previous bytecode and checker results.
`Iteration` records the two protocol calls and the built-in element types,
including map keys. Six loop programs matched prior bytecode and checker
results, including the non-iterable diagnostic.
The checker and codegen share the rule for opening a defer scope. Lowering
uses the depth to keep as the cleanup boundary on fallthrough, return, break
and continue. Five programs covering nested cleanup and exceptional exits
matched the earlier bytecode and checker results.

### 8B. Share machine-readable definitions

Create versioned definitions for instruction names, operand layouts, native signatures, primitive types and runtime errors. Generate declarations, validation tables and reference tables where practical. Keep behavior in readable implementation code, with fixtures for each backend. Validate generated files in CI and protect historic bytecode identifiers from accidental reuse.

`runtime/generate_contract.py` generates Rust opcode dispatch and version
gates, native arities and version gates, primitive codes and runtime error
declarations from the Python tables. `make check-llvm-inventory` checks the
generated file and the inventory's operand layouts. Pull requests compare
opcode and native identities with the base revision, including the version
and operand layout. The decoder retains explicit operand and range checks.

- [x] One new trait operation can be checked and emitted from the same semantic definition.
- [x] Checker settings do not change executable behavior. Preserve explicitly written reflection metadata.
- [x] Existing bytecode fixtures still load or receive a deliberate version diagnostic.

## Step 9 — Handle cycles and plan memory reclamation

```mah
let v = []
v.push(v)
print(v)
```

The Python VM reported a maximum recursion depth error. This example demonstrates a formatting issue. It does not by itself establish a memory leak.

1. Track object identities on the active formatting path. Emit `<cycle>` on re-entry and remove identities on exit, including error paths. A global visited set would incorrectly mark repeated siblings as cycles.
2. Add depth and output limits for deep acyclic structures. Distinguish debug display from serialization. JSON should reject cycles with a structured error because a cycle marker would silently alter the data.
3. Measure retained objects and memory over repeated requests, closure factories, detached tasks, promises, mutually linked containers and shared state. Separate host-managed Python memory from native ownership.
4. Inventory roots including stack frames, captured environments, globals, deferred closures, scheduler queues, worker handoffs and native handles. Document ownership and synchronization before selecting a collector.
5. Compare reference counting with cycle detection against tracing collection. Prototype on the native backend with the clearest retention evidence. Measure peak memory, throughput, pause time and correctness under concurrent work.

- [x] A self-referential vector renders a bounded result such as `[<cycle>]`. Shared acyclic children render normally twice.
- [ ] A written memory model identifies roots and safe collection points. Stress tests preserve live captures and demonstrate reclamation of unreachable cycles within an agreed budget.

Python, Rust and LLVM structural formatting now
track composite identities on the active formatting path and emit
`<cycle>` on re-entry. A regression covers a self-referential vector and
shared acyclic children. Structural display raises `RuntimeError.ArgumentError`
above 64 nested values or 1 MiB of UTF-8 per value. LLVM delegates those
limit errors to the Rust fallback. The existing `std:json`
serializer rejects cycles with `JsonError.Shape` (see `mah/std/json.test.mh`).
`python3 -m tests.measure_retention` measures repeated requests. The baseline
in `docs/VM_MEMORY.md` shows the largest Rust RSS growth for mutually linked
containers; Python reclaimed the tracked objects after collection. The same
document inventories roots, ownership and candidate safe points. The opt-in
Rust `cycle-prototype` reclaims cycles among literal vectors and maps. The
two-worker stress run preserved captures and reduced median peak RSS from
40,660 to 7,784 KiB. `tests.measure_retention --check-cycles` checks that
each worker leaves at most one allocation interval of discarded containers.
Coverage of other object families and a release budget remain open.

## Release order and definition of done

**First corrective release.** Merge the highlighter repair, evaluation fixes, indexing checks and diagnostic improvements as separate changes. Document any newly reported type errors and the side-effect behavior changes. Recompile existing source fixtures because old bytecode already contains the earlier evaluation order.

**Next opt-in release.** Introduce match warnings, strict nullability and lazy logic with migration examples. Reserve precedence and numeric changes that alter existing results for a documented compatibility boundary.

**Longer-term work.** Use conformance data to guide semantic lowering and memory work. Defer additional backends, reflection and decorator expansion, concurrency primitives, large framework work, macros and broader operator overloading until the correctness suite is dependable.

### Pull request checklist

- [ ] Link the finding and include the smallest program that demonstrates it.
- [ ] State the prior result, required result and compatibility impact.
- [ ] Include a regression that fails before the fix and passes afterward.
- [ ] Exercise the relevant CLI, checker, LSP, formatter and bytecode paths.
- [ ] Record Python, Rust and LLVM results separately. Explain skips.
- [ ] Update the reference, generated documentation and migration notes where behavior changes.
- [ ] For performance-sensitive work, compare compilation time, bytecode size, frame use and execution time against the baseline.

### Repository references

- [Test strategy](https://github.com/sina-salahshour/mahlang/blob/2fd9b45171135ef92db9f19b72a3518895cf6ad4/docs/TESTING.md)
- [Bytecode and runtime contract](https://github.com/sina-salahshour/mahlang/blob/2fd9b45171135ef92db9f19b72a3518895cf6ad4/docs/MAHC_FORMAT.md)
- [Static types](https://github.com/sina-salahshour/mahlang/blob/2fd9b45171135ef92db9f19b72a3518895cf6ad4/docs/TYPES.md)
- [Error propagation](https://github.com/sina-salahshour/mahlang/blob/2fd9b45171135ef92db9f19b72a3518895cf6ad4/docs/ERRORS.md)
- [Trait semantics](https://github.com/sina-salahshour/mahlang/blob/2fd9b45171135ef92db9f19b72a3518895cf6ad4/docs/TRAITS.md)
- [Rust VM](https://github.com/sina-salahshour/mahlang/blob/2fd9b45171135ef92db9f19b72a3518895cf6ad4/docs/RUST_VM.md)
- [LLVM runtime completeness](https://github.com/sina-salahshour/mahlang/blob/2fd9b45171135ef92db9f19b72a3518895cf6ad4/docs/MILESTONE_P13_LLVM_RUNTIME_COMPLETENESS.md)

