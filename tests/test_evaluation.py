"""Evaluation order through encoded and decoded bytecode."""

import unittest

from tests.support import run_source


class EvaluationOrderTests(unittest.TestCase):
    def test_operands_are_saved_before_later_arguments(self):
        setup = "let x = 1\nfn bump() { x = 9 2 }\nfn first(a, b) { a }\n"
        for expression, expected in (
            ("x + bump()", "3"),
            ("(x + 0) + bump()", "3"),
            ("[x, bump()]", "[1, 2]"),
            ("[x: bump()]", "[1: 2]"),
            ("first(x, bump())", "1"),
            ("first(a: x, b: bump())", "1"),
            ("first(x, ...[bump()])", "1"),
            ('first(a: x, **["b": bump()])', "1"),
        ):
            with self.subTest(expression=expression):
                self.assertEqual(run_source(setup + f"print({expression})"), expected + "\n")

    def test_callee_is_saved_before_evaluating_arguments(self):
        setup = "let f = fn(a) { 1 }\nfn swap() { f = fn(a) { 2 } 0 }\n"
        for expression in ("f(swap())", "f(...[swap()])", "(detach f(swap())).await"):
            with self.subTest(expression=expression):
                self.assertEqual(run_source(setup + f"print({expression})"), "1\n")

    def test_receivers_are_saved_before_evaluating_arguments(self):
        setup = """
        struct Box { value: Number }
        impl Box { fn get(self, ignored) { self.value } }
        let box = Box { value: 1 }
        fn swap() { box = Box { value: 9 } 0 }
        """
        for expression in (
            "box.get(swap())",
            "box.get(ignored: swap())",
            "box.get(...[swap()])",
            "Box.get(box, swap())",
            "(detach box.get(ignored: swap())).await",
        ):
            with self.subTest(expression=expression):
                self.assertEqual(run_source(setup + f"print({expression})"), "1\n")
        self.assertEqual(
            run_source("let v = [1]\nfn swap() { v = [9] 0 }\nprint(Index.index(v, swap()))"),
            "1\n",
        )

    def test_saving_a_value_preserves_reference_identity(self):
        self.assertEqual(
            run_source("""
            let v = [1]
            let alias = v
            fn change() { v = [9] alias.push(2) 0 }
            fn first(a, b) { a }
            let saved = first(v, change())
            print(saved == alias, saved, v)
            """),
            "true [1, 2] [9]\n",
        )

    def test_index_assignment_saves_rhs_and_receiver_in_order(self):
        self.assertEqual(
            run_source("""
            let value = 1
            let original = [0]
            let target = original
            fn rhs() { print("rhs") value }
            fn receiver() { print("receiver") value = 9 target }
            fn key() { print("key") target = [8] 0 }
            receiver()[key()] = rhs()
            print(original[0], target[0])
            target = original
            value = 2
            receiver()[key()] = value
            print(original[0], target[0])
            target = original
            target[key()] = 3
            print(original[0], target[0])
            target = original
            print(target[key()], target[0])
            """),
            "rhs\nreceiver\nkey\n1 8\nreceiver\nkey\n2 8\nkey\n3 8\nkey\n3 8\n",
        )

    def test_struct_and_enum_fields_are_saved_in_source_order(self):
        self.assertEqual(
            run_source("""
            struct Pair { a: Number, b: Number }
            enum Choice { Pair { a: Number, b: Number } }
            let x = 1
            fn bump() { x = 9 2 }
            let pair = Pair { a: x, b: bump() }
            x = 1
            let choice = Choice.Pair { a: x, b: bump() }
            print(pair.a, pair.b)
            print(match choice { Choice.Pair { a, b } => { [a, b] } })
            """),
            "1 2\n[1, 2]\n",
        )

    def test_field_hook_cannot_redirect_an_assignment(self):
        self.assertEqual(
            run_source("""
            import reflect from "std:reflect"
            let target = none
            let replacement = none
            fn redirect(v, info) { v }
            impl reflect.WrapField for redirect {
                fn set(self, v, info) {
                    if replacement != none { target = replacement }
                    v
                }
            }
            struct Box { @redirect value: Number }
            target = Box { value: 1 }
            let original = target
            replacement = Box { value: 9 }
            target.value = 2
            print(original.value, target.value)
            """),
            "2 9\n",
        )

    def test_print_saves_arguments_and_evaluates_options_in_source_order(self):
        self.assertEqual(
            run_source("""
            let x = 1
            let separator = "-"
            fn ending() { print("end") x = 9 "!" }
            fn flush() { print("flush") separator = "+" false }
            print(x, x, end: ending(), sep: separator, flush: flush())
            """),
            "end\nflush\n1-1!",
        )
        self.assertEqual(
            run_source("""
            let x = 1
            struct Label {}
            impl Printable for Label { fn to_string(self) { x = 9 "label" } }
            print(Label {}, x)
            print(x)
            """),
            "label 1\n9\n",
        )

    def test_return_and_block_results_survive_defer(self):
        self.assertEqual(
            run_source("""
            fn explicit() {
                let x = 1
                defer { print(x) x = 9 }
                { defer { print("inner") x = 2 } return x }
            }
            fn implicit() { let x = 1 defer { x = 9 } x }
            fn block() {
                let x = 1
                let saved = { defer { x = 9 } x }
                [saved, x]
            }
            fn loop() { let x = 1 while true { defer { x = 9 } break x } }
            print(explicit(), implicit(), block(), loop())
            """),
            "inner\n2\n1 1 [1, 9] 1\n",
        )

    def test_deferred_throw_can_replace_a_pending_return(self):
        self.assertEqual(
            run_source("""
            enum E { Failed }
            impl Error for E {}
            fn f() {
                let x = 1
                defer print("outer")
                { defer throw E.Failed return x }
            }
            print(try { f() } catch { E.Failed => { "caught" } })
            """),
            "outer\ncaught\n",
        )

    def test_failed_guard_cannot_replace_the_match_subject(self):
        self.assertEqual(
            run_source("""
            let x = 1
            fn guard() { x = 2 false }
            print(match x { 1 if guard() => { 0 } 1 => { 1 } 2 => { 2 } })
            print(x)
            """),
            "1\n2\n",
        )

    def test_later_match_arms_see_mutations_to_the_original_subject(self):
        self.assertEqual(
            run_source("""
            struct Box { value: Number }
            let box = Box { value: 1 }
            let alias = box
            let calls = 0
            fn guard() { calls = calls + 1 box = Box { value: 9 } alias.value = 2 false }
            print(match box {
                Box { value: 1 } if guard() => { 0 }
                Box { value: 2 } => { 2 }
                _ => { 9 }
            })
            print(calls, box.value)
            """),
            "2\n1 9\n",
        )
