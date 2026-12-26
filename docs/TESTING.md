# Testing Mah

## Running the suite

```sh
make test
# or directly:
python3 -m unittest discover -s tests -t . -v
```

No dependencies to install — the suite uses only Python's standard-library
`unittest`, matching this project's zero-dependency ethos (see the LSP's
own "pure Python, standard library only" design in `README.md`). Any test
file can also be run standalone (`python3 tests/test_language.py`) —
useful while iterating on one area.

## Layout

The GitHub Actions conformance and LLVM inventory jobs reuse a successful
result when the tested files and runner match. The job summary links to the
original run. Documentation and website-only edits normally reuse that result;
the Shiki grammar and project templates are exceptions because tests read them.
On a cache miss, the jobs run normally. Pull requests still compare bytecode
identifiers against the current base revision, even on a cache hit.

After editing bytecode or runtime declarations, regenerate the Rust tables
with `python3 runtime/generate_contract.py`. `make check-llvm-inventory`
checks that they match the Python definitions, validates the LLVM inventory
and runs the Rust inventory tests.

- `tests/support.py` — the only place that knows how to wire
  lexer → parser → resolve → codegen → `run_code` together and capture
  stdout/stdin. Test files call `run_source(mah_code, stdin="")` (in-memory
  snippet) or `run_file(path, stdin="")` (a real file, so relative
  `import`s resolve). **Don't reimplement this plumbing in a new test
  file** — import it from here, the same way `mah.py` itself does.
- `tests/test_lexer.py`, `tests/test_parser.py` — narrow unit tests
  pinning down tokenization and AST shape (precedence/associativity,
  `fn`-desugaring) directly, independent of running any code.
- `tests/test_language.py` — end-to-end behavioral tests: run real Mah
  source through the whole pipeline, assert on what it prints or that it
  raises. This is where most language-semantics coverage belongs (it
  exercises the actual user-visible contract, and survives internal
  refactors of resolve.py/codegen.py that don't change behavior).
- `tests/test_examples.py` — golden-output tests for everything under
  `examples/`.
- `tests/conformance/cases.json` and `tests/test_conformance.py` — named,
  deterministic source fixtures with written runtime or compile-diagnostic
  expectations. `make test` checks them on Python; `make test-rust` checks
  the same fixtures on Rust. Keep the fixture's expected result independent
  of another VM's output. The suite also runs fixed-seed bounded arithmetic
  generation against a separate oracle and checks formatting and runtime
  behavior before and after formatting. Failed generated properties report
  the seed, case, backend and a reduced expression. LLVM fixtures marked
  `llvm_no_fallback` run through all available direct runners in the LLVM
  smoke suite.
- `python3 -m tests.conformance_report` runs the named fixtures on a shared
  bytecode artifact and reports counts per backend. Build with `make vm`
  and `make llvm` for native coverage. The CI job records unavailable LLVM
  runs as unverified. A push can use a runner with `libLLVM.so.23.1` via the
  repository variable `MAH_LLVM_RUNNER`.
- `mah/std/*.test.mh` (M28) — the standard library's own tests, written in
  Mah with `std:test` and run by `mah test` (`mah test --file
  mah/std/math.test.mh`). `tests/test_stdlib.py` runs every one of them on
  the VM `MAH_TEST_VM` selects, so `make test`/`make test-rust` cover them.
  (Mah *programs'* tests, in user projects, are `mah test`'s job too — see
  `docs/MAH_TEST.md`; this file is about testing the implementation.) These are the project's existing demo programs; the tests
  just pin their current output so a regression is caught immediately.

## The policy — read this before finishing any milestone

**Every implementation milestone must land with tests.** An example file
under `examples/` is for a human to read and run
by hand; it is not checked by `make test` and will not catch a regression
by itself. Concretely, when you add or change language behavior:

1. Add or extend a test in `tests/test_language.py` (or a new
   `tests/test_<feature>.py` for a big enough feature — structs and enums
   each probably warrant their own file once they land) covering the new
   behavior's happy path *and* its error cases (undefined-name-shaped
   mistakes, arity/shape mismatches, wrong-context-use like `break`
   outside a loop — whatever the equivalent misuse is for the new
   construct).
2. If the change affects parsing/precedence/AST shape specifically, add a
   narrow test to `tests/test_parser.py` the way `FnDesugaringTests` does
   for M1's `fn`-unification, not just an end-to-end one — it pinpoints
   *which layer* broke much faster than an end-to-end failure does.
3. Run `make test` and confirm it's green before considering the
   milestone done. A milestone that changes runtime behavior on purpose
   (not a bug fix — an intentional semantic change) must also update
   whichever existing test asserted the old behavior, in the same change,
   with a comment or commit message saying why — never just delete an
   inconvenient assertion.
4. This applies whether you're implementing directly or delegating to a
   subagent (see `.claude/skills/mah-add-feature/SKILL.md`) — the task
   handed to a subagent should explicitly say "add tests to
   tests/test_language.py" and list the scenarios, the same way you'd
   list them for `examples/*.mh` today. `docs/_archive/V2_DESIGN.md`'s milestone
   writeups already record which manual scenarios were checked for M0/M1
   (written before this policy existed) — from M2 onward those scenarios
   should be actual test functions, not just prose in the design doc.

This mirrors how M0 and M1 were *actually* verified (a list of manual
`python3 mah.py <snippet>` checks) — the tests in this directory as of M1
landing are exactly those checks, now automated and pinned so they don't
have to be re-derived and re-run by hand for every future change.
