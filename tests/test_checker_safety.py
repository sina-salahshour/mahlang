"""Match coverage and opt-in checking through Mah's public entry points."""

import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from mah.compiler.driver import compile_to_bytes, type_check
from mah.format import format_source
from mah.lsp import analysis
from tests.support import run_source


def messages(source, **options):
    return [d.message for d in type_check(text=source, **options)[1]]


class MatchCoverageTests(unittest.TestCase):
    def test_missing_and_unreachable_variants(self):
        source = """
        enum E { A, B, C }
        fn f(e: E, guard: Bool) {
            match e {
                _ if guard => { 0 }
                E.A => { 1 }
                E.A => { 2 }
                E.B if true => { 3 }
            }
        }
        """
        diagnostics = type_check(text=source)[1]
        self.assertEqual([d.message for d in diagnostics], [
            "Non-exhaustive match. Missing: E.C", "Unreachable match arm",
        ])
        self.assertTrue(all(d.kind == "warning" for d in diagnostics))
        compile_to_bytes(text=source, check="strict")

    def test_nested_payload_witness_and_exhaustive_matches(self):
        source = """
        enum E { A { inner: Option<Bool>, flag: Bool }, B }
        fn f(e: E) {
            match e {
                E.A { flag: true, inner: some(_) } => { 1 }
                E.A { inner: some(true), flag: false } => { 2 }
                E.A { inner: none, flag: _ } => { 3 }
                E.B => { 4 }
            }
        }
        """
        self.assertEqual(messages(source), ["Non-exhaustive match. Missing: E.A { inner: some(false), flag: false }"])
        complete = 'fn f(x: Bool) { match x { true => { 1 } false => { 0 } } }\n'
        complete += 'fn g(x: Option<Bool>) { match x { some(true) => { 1 } some(false) => { 2 } none => { 0 } } }'
        self.assertEqual(messages(complete), [])

    def test_open_ranges_and_fallbacks(self):
        self.assertEqual(
            messages('fn f(x: Number) { match x { 0..10 => { 1 } 5 => { 2 } } }'),
            ["Match may be incomplete. Add a fallback arm.", "Unreachable match arm"],
        )
        self.assertEqual(
            messages('fn f(x: Number) { match x { _ => { 1 } 5 => { 2 } } }'),
            ["Unreachable match arm"],
        )

    def test_recursive_payloads_terminate(self):
        source = """
        enum List { Empty, Cons { tail: List } }
        fn f(list: List) {
            match list {
                List.Empty => { 0 }
                List.Cons { tail: List.Empty } => { 1 }
            }
        }
        """
        self.assertEqual(messages(source), [
            "Non-exhaustive match. Missing: List.Cons { tail: List.Cons { tail: _ } }",
        ])

    def test_quick_fix_insertions_compile_for_namespaced_variants(self):
        with TemporaryDirectory() as work:
            path = Path(work) / "main.mh"
            lib = path.parent / "lib.mh"
            lib.write_text("export enum E { A, B { value: Number } }\n", encoding="utf-8")
            source = 'import lib from "lib"\nfn f(e: lib.E) {\n    match e {\n        lib.E.A => { 1 }\n    }\n}\n'
            path.write_text(source, encoding="utf-8")
            diagnostics = analysis.get_diagnostics(source, str(path))
            self.assertEqual(diagnostics[0]["code"], "incomplete-match")
            fixes = analysis.get_code_actions(path.as_uri(), source, 2, 2, path=str(path), diagnostics=diagnostics)
            (fix,) = [a for a in fixes if a["kind"] == "quickfix"]
            (edit,) = fix["edit"]["changes"][path.as_uri()]
            pos = edit["range"]["start"]
            offset = analysis.position_to_offset(source, pos["line"], pos["character"])
            fixed = source[:offset] + edit["newText"] + source[offset:]
            self.assertIn("lib.E.B { value: _ }", fixed)
            compile_to_bytes(path=str(path), text=fixed, check="strict")
            self.assertEqual(analysis.get_diagnostics(fixed, str(path)), [])


class NullabilityTests(unittest.TestCase):
    def test_lazy_guards_narrow_receivers_only_on_reachable_paths(self):
        source = '''
        fn nonempty(s: String?) -> Bool { s != none && s.len() > 0 }
        fn empty(s: String?) -> Bool { s == none || s.len() == 0 }
        fn fallback(s: String?) -> String { if s == none { s.unwrap_or("missing") } else { s } }
        fn size(s: String?) -> Number {
            if s != none && s.len() > 0 { s.len() } else { 0 }
        }
        print(nonempty(none), empty(none), size("abc"), fallback(none))
        '''
        self.assertEqual(messages(source, strict_nullability=True), [])
        self.assertEqual(run_source(source), "false true 3 missing\n")
        for expr in ("s != none & s.len() > 0", "s != none || s.len() > 0", "s == none && s.len() > 0"):
            with self.subTest(expr=expr):
                self.assertTrue(messages(f"fn test(s: String?) {{ {expr} }}", strict_nullability=True))

    def test_lazy_guard_does_not_restore_a_mutated_receiver(self):
        source = '''
        let s: String? = "abc"
        fn reset() { s = none; true }
        if s != none && reset() { print(s.len()) }
        '''
        self.assertEqual(messages(source, strict_nullability=True), ["Check String? for none before calling 'len'"])

    def test_lookup_and_return_checks_are_opt_in(self):
        source = """
        let numbers: Vector<Number> = [1]
        let n: Number = numbers[3]
        fn f(x: Number) -> Number { if x > 0 { return 1 } }
        """
        self.assertEqual(messages(source), [])
        self.assertEqual(messages(source, strict_nullability=True), [
            "Type mismatch: expected Number, found Number?",
            "Type mismatch in the returned value: expected Number, found None",
        ])

    def test_narrowed_lookup_and_tagged_option_keep_their_runtime_values(self):
        source = """
        let data: Map<String, Number?> = ["present": none, "score": 5]
        let score: Number? = data["score"]
        fn read(x: Number?) -> Number {
            if x == none { return 0 }
            x + 1
        }
        let tagged: Option<Number?> = some(none)
        let absent: Option<Number> = none
        fn optional(present: Bool) -> Option<Number> {
            if present { some(1) } else { none }
        }
        print(read(score), data.has("present"), data.has("missing"), data["missing"])
        print(tagged, absent)
        """
        self.assertEqual(messages(source, strict_nullability=True), [])
        self.assertEqual(
            compile_to_bytes(text=source, check="strict", strict_nullability=True),
            compile_to_bytes(text=source),
        )
        self.assertEqual(run_source(source), "6 true false none\nsome(none) none\n")
        self.assertEqual(run_source(format_source(source)), "6 true false none\nsome(none) none\n")

    def test_reassignment_and_captured_mutation_invalidate_narrowing(self):
        for mutation, setup in (
            ("x = none", ""),
            ("reset()", "fn reset() { x = none }"),
            ("if true { x = none }", ""),
        ):
            with self.subTest(mutation=mutation):
                source = f"let x: Number? = 1\n{setup}\nif x != none {{ {mutation}; print(x * 2) }}"
                self.assertEqual(messages(source, strict_nullability=True), ["Can't apply '*' to Number? and Number"])

    def test_vector_pop_string_and_bytes_access_and_slices(self):
        source = """
        let v = [1]
        let popped: Number? = v.pop()
        let char: String? = "abc"[0]
        let byte: Number? = "abc".to_bytes()[0]
        let slice: Vector<Number> = v[-2..-1]
        """
        self.assertEqual(messages(source, strict_nullability=True), [])

    def test_project_option_is_used_by_the_cli_and_editor(self):
        with TemporaryDirectory() as work:
            root = Path(work)
            path = root / "main.mh"
            source = "let values = [1]\nlet number: Number = values[5]\n"
            path.write_text(source, encoding="utf-8")
            (root / "mah-project.toml").write_text(
                '[package]\nname = "probe"\nversion = "0.1.0"\nentry = "main.mh"\n'
                '[types]\ncheck = "strict"\nstrict_nullability = true\n',
                encoding="utf-8",
            )
            result = subprocess.run([sys.executable, "-m", "mah", "check", path], capture_output=True, text=True)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("expected Number, found Number?", result.stdout)
            self.assertIn("found Number?", analysis.get_diagnostics(source, str(path))[0]["message"])


class UnknownNarrowingTests(unittest.TestCase):
    def test_unknown_operations_require_narrowing_and_recover(self):
        source = """
        let x: Unknown = 3
        let y = x + 1
        print(y.value)
        let n: Number = "wrong"
        """
        self.assertEqual(messages(source, report_unsupported=True), [
            "Narrow Unknown before using it as an operand",
            "Type mismatch: expected Number, found String",
        ])

    def test_reflection_type_guard_recovers_a_concrete_type(self):
        source = """
        import reflect from "std:reflect"
        let value: Unknown = 3
        if reflect.type_of(value) == Number {
            let n: Number = value + 1
            print(n)
        }
        """
        self.assertEqual(messages(source, report_unsupported=True), [])
        self.assertEqual(run_source(source), "4\n")

    def test_reflection_type_guard_leaves_generic_arguments_hidden(self):
        source = """
        import reflect from "std:reflect"
        let value: Unknown = [1]
        if reflect.type_of(value) == Vector {
            print(value.len())
            value.push("not a number")
        }
        """
        self.assertEqual(messages(source, report_unsupported=True), [
            "Cannot assign to a value with an unknown type argument",
        ])

    def test_unsupported_method_analysis_is_reported_in_explicit_mode(self):
        source = 'struct Box {}\nlet box = Box {}\nbox.missing()'
        self.assertEqual(messages(source), [])
        self.assertEqual(messages(source, report_unsupported=True), ["Cannot resolve method 'missing' for Box"])
