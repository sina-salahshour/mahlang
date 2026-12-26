"""Small, named source fixtures checked against written backend expectations.

Run the same cases under the Python VM with `make test` and under Rust with
`make test-rust`. Expectations are deliberately independent of VM-to-VM
agreement so a shared compiler regression still fails.
"""

import json
import operator
import os
from pathlib import Path
import random
import unittest

from mah.bytecode.decode import decode
from mah.bytecode.encode import encode
from mah.format import format_source
from tests.support import _run_capturing, compile_bytes, run_source_and_error


CASES = Path(__file__).parent / "conformance" / "cases.json"
INTEGER_OPS = {"+": operator.add, "-": operator.sub, "*": operator.mul}


def integer_expression(rng, depth):
    if depth == 0 or rng.random() < 0.28:
        return rng.randrange(10)
    left = integer_expression(rng, depth - 1)
    right = integer_expression(rng, depth - 1)
    return (rng.choice(tuple(INTEGER_OPS)), left, right)


def render_integer(expr):
    if isinstance(expr, int):
        return str(expr), expr
    op, left, right = expr
    left_text, a = render_integer(left)
    right_text, b = render_integer(right)
    return f"({left_text} {op} {right_text})", INTEGER_OPS[op](a, b)


def simpler_expressions(expr):
    if isinstance(expr, int):
        if expr:
            yield 0
        return
    op, left, right = expr
    yield left
    yield right
    for child in simpler_expressions(left):
        yield (op, child, right)
    for child in simpler_expressions(right):
        yield (op, left, child)


def minimize(expr, fails):
    """Keep the first smaller expression that still fails the same property."""
    while True:
        smaller = next((candidate for candidate in simpler_expressions(expr) if fails(candidate)), None)
        if smaller is None:
            return expr
        expr = smaller


def assert_written_stdout(actual, expected):
    if actual != expected:
        raise AssertionError(f"stdout differs from fixture: expected {expected!r}, got {actual!r}")


class ConformanceFixtureTests(unittest.TestCase):
    def test_cases_match_written_expectations(self):
        cases = json.loads(CASES.read_text(encoding="utf-8"))
        ids = [case["id"] for case in cases]
        self.assertEqual(len(ids), len(set(ids)), "conformance fixture IDs must be unique")

        for case in cases:
            with self.subTest(case=case["id"]):
                expected = case["expected"]
                if case["stage"] == "compile_error":
                    with self.assertRaises(Exception) as caught:
                        compile_bytes(text=case["source"])
                    error = caught.exception
                    self.assertEqual(type(error).__name__, expected["diagnostic_category"])
                    self.assertEqual(str(error), expected["diagnostic"])
                    self.assertEqual(expected["status"], 1)
                    continue

                self.assertEqual(case["stage"], "runtime")
                source = case["source"]
                data = compile_bytes(text=source)
                self.assertEqual(encode(decode(data)), data)
                stdout, error = _run_capturing(data, "")
                if case.get("check_format"):
                    self.assertEqual(run_source_and_error(format_source(source)), (expected["stdout"], None))
                assert_written_stdout(stdout, expected["stdout"])
                self.assertEqual(int(error is not None), expected["status"])
                if expected["error"] is None:
                    self.assertIsNone(error)
                else:
                    self.assertEqual(str(error), expected["error"])

    def test_written_expectation_rejects_matching_wrong_backend_outputs(self):
        outputs_from_two_vms = ("same but wrong\n", "same but wrong\n")
        written_expectation = "expected answer\n"
        for output in outputs_from_two_vms:
            with self.assertRaisesRegex(AssertionError, "differs from fixture"):
                assert_written_stdout(output, written_expectation)

    def test_fixed_seed_bounded_integer_programs_match_oracle_and_formatter(self):
        seed = 0xC0FFEE
        rng = random.Random(seed)

        def check(expr):
            text, expected = render_integer(expr)
            source = f"print({text})\n"
            formatted = format_source(source)
            data = compile_bytes(text=source)
            if _run_capturing(data, "") != (f"{expected}\n", None):
                return "arithmetic"
            if run_source_and_error(formatted) != (f"{expected}\n", None):
                return "formatted arithmetic"
            if format_source(formatted) != formatted:
                return "formatter idempotence"
            if encode(decode(data)) != data:
                return "bytecode round trip"

        for case_index in range(40):
            with self.subTest(seed=seed, case=case_index):
                expr = integer_expression(rng, 3)
                failure = check(expr)
                if failure:
                    reduced = minimize(expr, lambda candidate: check(candidate) == failure)
                    text, expected = render_integer(reduced)
                    self.fail(f"{failure} on {os.getenv('MAH_TEST_VM', 'python')}: print({text}), expected {expected}")

    def test_reducer_preserves_the_failing_operation(self):
        expr = ("+", ("*", 7, 3), ("-", 2, 1))
        self.assertEqual(minimize(expr, lambda e: "*" in render_integer(e)[0]), ("*", 0, 0))
