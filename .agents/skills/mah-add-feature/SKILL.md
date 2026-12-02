---
name: mah-add-feature
description: Add or change a Mah language construct (syntax, operator, statement, builtin) across the whole pipeline — lexer, parser, AST, resolver, codegen, VM, tests, tree-sitter grammar, and LSP. Use whenever the user asks to add/change Mah syntax or semantics, not just discuss the language.
---

# Adding a Mah language feature

Read `docs/V2_DESIGN.md` (current design + landed-milestone writeups),
`docs/NEXT_PHASES.md` (deferred work, and constraints already-landed code
must respect for it), and `docs/TESTING.md` first if you haven't already.
**Note:** `docs/ARCHITECTURE.md`/`GRAMMAR_DSL.md`/`RUNTIME.md` describe the
*pre-M0* grammar-generator pipeline (`mah.lang`, `actions.py`) — that
pipeline is retired; don't follow their workflow, they're historical
reference only (each has a banner saying so).

For a full milestone, read `docs/DEVELOPMENT_WORKFLOW.md` before dividing
the work. Delegate to a Codex subagent only when the user or applicable
project instructions authorize delegation. Give any subagent a narrow,
reviewable spec with the relevant files, design decisions, and checks.
Keep integration and final verification with the primary Codex agent; if a
separate implementation agent is appropriate and model selection is
available, use a fast Codex model such as GPT-6.2-Sol for that bounded task.

The current pipeline is hand-written: `preprocessor.py` (imports/exports,
rarely needs touching) → `compiler/lexer.py` → `compiler/parser.py`
(builds the AST in `compiler/ast_nodes.py`) → `compiler/resolve.py`
(scope/address resolution) → `compiler/codegen.py` (emits IR tuples) →
`bytecode/lower.py` (turns them into the portable `.mahc` format, see
`docs/MAHC_FORMAT.md`) → `code_interpreter.py`'s `run_program` (executes
only that format), with `runtime_values.py`
holding shared heap-object types (`Frame`, `Closure`, `NONE_VALUE`, and
whatever M2+ adds — `StructInstance`, `EnumInstance`, etc.). A feature
typically touches several of these **in this order**:

## 1. Lexer: `compiler/lexer.py`

New keyword or symbol → add it to `KEYWORDS` (put multi-char keywords
before anything that could prefix-match them as an identifier — not an
issue currently since identifiers and keywords are disambiguated by exact
string match, but check `TokenType`/`_SINGLE_CHAR`/`_TWO_CHAR` for the
existing pattern). New literal *shape* (not just a keyword) → extend
`get_next_token`'s character-class dispatch (see how `NUMBER`/`STRING`
work) and add a `TokenType`.

## 2. AST: `compiler/ast_nodes.py`

Add a `@dataclass` node for the new construct. Look at how `FnExpr` is
shaped (M1) for the pattern of "resolver fills in extra fields after
construction" (e.g. `address`, `frame_level`) — declare those fields with
`field(default=None, repr=False)` so the parser doesn't need to know about
them.

## 3. Parser: `compiler/parser.py`

Hand-written recursive-descent — no grammar-conflict machinery to satisfy,
but keep the precedence chain (`_parse_or_and` → `_parse_compare` →
`_parse_additive` → `_parse_multiplicative` → `_parse_unary` → `_parse_pow`
→ `_parse_primary`) in mind: a new binary operator goes into whichever
level it belongs at (or a new level between two existing ones — see that
chain's comment for v1's non-standard precedence choices, preserved
deliberately). A new statement form gets a branch in `parse_stmt`; a new
expression form gets one in `_parse_primary`.

## 4. Resolve: `compiler/resolve.py`

This is where scoping/addressing happens — read its module docstring
first, it explains frame levels vs. lexical scopes and the `(depth, slot)`
addressing scheme in detail (M1). If your feature introduces a new kind of
declaration, decide: does it need its own frame level (only `fn` bodies do
today), or does it just need a slot in the current one (`let`-like)? If it
introduces a new kind of name lookup, extend `_lookup`/`_declare` rather
than duplicating scope-walking logic.

## 5. Codegen: `compiler/codegen.py`

Emit `(op, arg1, arg2, dest)` tuples via `self.buf.emit(...)`; addresses
are always `(depth, slot)` tuples (`self._temp()` for a fresh scratch
value). For control flow, copy the `_gen_if`/`_gen_while` backpatch
pattern (emit a placeholder, remember its address, patch it once the
target is known) — don't invent a different mechanism. If the feature
needs a new heap object kind (like M1's `Closure`), add the class to
`runtime_values.py`, not here.

## 6. Bytecode + VM: `bytecode/` and `code_interpreter.py`

Since M14 the VM runs only the portable `.mahc` format, and
`docs/MAHC_FORMAT.md` is its **normative spec** — other people may implement
VMs from it, so a feature isn't done until that document describes it.

- **Needs a host capability** (I/O, files, sockets, string utilities, OS)?
  Don't add an opcode, and don't add syntax either. Add a **native** and
  expose it through a **standard library module** (M27, docs/STDLIB.md):
  a dotted name + arity in `bytecode/format.py`'s `NATIVE_ARITIES` and its
  minor in `NATIVE_SINCE_MINOR` (bump `MINOR` if it's the first native of
  a new version), an `impl(ctx, args)` in `mah/natives.py`, the same in
  the Rust VM (`runtime/src/vm/link.rs` + `natives.rs`, and
  `native_since_minor` in `runtime/src/decode.rs`), a row in
  `MAHC_FORMAT.md` §4.4, and an `export extern fn NAME(params: T) -> R =
  "module.native"` in `mah/std/<module>.mh` (only std modules may use
  `extern fn`). No lowering rule is needed: `extern fn` lowers to the
  `native` opcode by itself. Add parity cases to
  `runtime/tests/vm_diff.py`, and Mah-level tests for the module in
  `mah/std/<module>.test.mh` (`std:test` + `test "..." { }` blocks; M28 --
  `tests/test_stdlib.py` runs every std test file on both VMs).
- **A new native *method*** on a built-in type (like M29's String
  methods): implement it in both VMs' method tables
  (`code_interpreter.py` + `mah/string_methods.py`-style module, and
  `runtime/src/vm/methods.rs`/`exec.rs`), add it to the resolver's native
  inherent table (`resolve.py`, for completion/hover/`Type.f(...)`) and the
  checker's `_native_method` signatures, list its name in
  `format.NATIVE_METHOD_SINCE_MINOR` (methods are called by name, so the
  encoder gates the file's minor on the names it calls), and document it
  in `MAHC_FORMAT.md` §6.7. Define every edge case explicitly rather than
  inheriting Python's or Rust's library semantics, and add `vm_diff.py`
  parity cases.
- **Needs a genuinely new instruction**: add it to `bytecode/format.py`'s
  `OPCODES` (a reserved code + operand kinds), map the IR tuple to it in
  `bytecode/lower.py` (lowering stays 1:1 per instruction), handle it in
  `code_interpreter.py` (link step + a `case` in the step loop), and
  document its operands and semantics in `MAHC_FORMAT.md` §4.6/§6 with a
  minor-version bump. `encode.py`/`decode.py`/`disasm.py` are table-driven
  and pick up new operand kinds from `OPCODES`.
- VM runtime errors raise `MahRuntimeError` with a plain message; the step
  loop adds the source location from the DEBUG section. Never put
  `at position ...` in a VM message.
- The VM must never import `mah.compiler`/`mah.preprocessor`/`mah.lsp`
  (a test enforces this).
- **Port it to the Rust VM too** (`runtime/`, see `docs/RUST_VM.md`): a
  new opcode goes in `runtime/src/decode.rs` and `vm.rs`, a native in
  `vm.rs`, with the same error messages as the Python VM. `make test-rust`
  runs the whole suite on the Rust VM and must stay green as well.

## 7. Test it — do this before calling the feature done, not after

**Read `docs/TESTING.md` — every feature needs tests, not just an example
file.** Concretely:

```sh
make test                                       # must stay green
make test-rust                                  # same suite on the Rust VM
python -m mah build examples/your_test.mh       # writes examples/your_test.mahc
python -m mah dis examples/your_test.mahc       # eyeball the bytecode
python -m mah run examples/your_test.mh         # run it
```

- Add test cases to `tests/test_language.py` (happy path + the feature's
  error cases — undefined-name-shaped mistakes, arity/shape mismatches,
  wrong-context misuse). A big new feature (structs, enums, pattern
  matching) probably deserves its own `tests/test_<feature>.py`.
- Behavior of a standard library module is best tested in Mah itself:
  `mah/std/<module>.test.mh`, run with `mah test --file ...` (see
  `docs/MAH_TEST.md`). The Python tests remain the place for compiler/VM
  behavior and for error cases a Mah test can't express (compile errors).
- If the change is about parsing/precedence/AST shape, also add a narrow
  test to `tests/test_parser.py` (see `FnDesugaringTests` for the pattern)
  — it isolates a broken layer far faster than an end-to-end failure.
- Add a small example under `examples/` too, for a human to read — but it
  is *not* a substitute for the automated test, since nothing runs it
  automatically.
- If the change is an intentional behavior change (not a bug fix), update
  whichever existing test asserted the old behavior in the same change,
  and say why — never just delete an inconvenient assertion.

## 8. Editor support (do this before calling the feature done)

The LSP is live and working (`mah/lsp/`, rebuilt on the real resolver
across M6-M9 and a later hover/completion follow-up — see
`docs/V2_DESIGN.md`) — a new keyword or builtin needs to show up there,
not just in the compiler:

- **`syntax-highlight/grammar.js`** — mirror the new syntax by hand (a
  hand-maintained tree-sitter grammar, not generated from anything).
  Update `syntax-highlight/queries/mah/highlights.scm` if new syntax needs
  new highlight groups.
- **`editors/vscode/syntaxes/mah.tmLanguage.json`** — the VS Code
  extension's own TextMate grammar, hand-maintained separately from the
  tree-sitter one above (VS Code has no public API for a third-party
  extension to register a tree-sitter-based grammar — TextMate is the only
  option). A new keyword needs a pattern here too, or it won't highlight
  in VS Code even though it does in Neovim.
- **`mah/lsp/analysis.py`** — a new reserved keyword needs an entry in
  `KEYWORD_TOKENS`/`KEYWORD_DOCS` (or `BUILTIN_TOKENS`/`BUILTIN_DOCS` for a
  builtin-function-shaped addition like `print`/`sleep_async`) so hover and
  completion pick it up automatically — both dispatch off these same
  tables, no separate registration needed. If the feature adds a new kind
  of *declaration* (like M2's structs, M3's enums) rather than just a
  keyword, check whether it needs its own position-tracking in
  `compiler/resolve.py` for hover/go-to-definition to describe it (see
  `type_position_index` for the struct/enum precedent) — variables/
  functions already get this for free via `position_index`.
- Add or extend a test in `tests/test_lsp_*.py` covering hover on the new
  keyword/construct, matching the pattern already there for existing
  keywords/builtins.

## 9. Project templates (`mah/project/templates/`) — do this too

`mah init` copies this directory into every new project, and two of its
files are documentation that users and **LLMs rely on to write Mah
correctly**. A language change isn't done until they describe it:

- **`docs/mah-language.md`**: the complete language reference. Add the new
  syntax or builtin with a short, *compiling* example, and remove the item
  from its "Not available" list if you've lifted a limitation (e.g. arrays,
  `for`, string methods). Keep the gotchas section honest.
- **`AGENTS.md`**: update it if commands, the project layout, or the
  manifest (`mah-project.toml` template) change.
- `init` copies every file in the directory (`gitignore` → `.gitignore`),
  with `{{name}}` replaced by the package name. Adding a template file needs
  no code change.
- `tests/test_project.py` enforces what it can: every doc example compiles
  (`DocsSanityTests`), and every keyword, built-in type, and system trait
  appears in the reference (`TemplateDriftTests`). A failure there after a
  language change means **update the doc**, not the test.

## 10. Website docs and changelog (`www/`)

Update the website docs and the changelog via
`.agents/skills/update-docs/SKILL.md` — it explains which files under
`www/content/` to touch and how to add a changelog entry for this change.

## Common mistakes

- Forgetting step 9 — new projects then ship docs that teach LLMs the old
  language.
- Skipping step 7 — an example file that "looks right" when you eyeball
  its output is not a regression test; the next change can silently break
  it with nothing catching it.
- Forgetting that only `fn` bodies create a new frame level (`resolve.py`)
  — a new block-like construct (e.g. a future `match` arm) almost
  certainly shares the enclosing function's frame level, it doesn't get
  its own.
- Introducing a new heap value kind and forgetting `_to_str` in
  `code_interpreter.py` needs to know how to print it (see how `bool` and
  `NONE_VALUE` are special-cased there, checked *before* the generic
  numeric branch since `bool` is a Python `int` subclass).
- Assuming `mah.lang`/`compiler-generator/`/`actions.py` are relevant —
  they're retired (see `docs/V2_DESIGN.md`'s M0 entry). If you find
  yourself editing `mah.lang`, stop — you're following stale docs.
