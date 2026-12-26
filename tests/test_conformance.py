"""Small, named source fixtures checked against written backend expectations.

Run the same cases under the Python VM with `make test` and under Rust with
`make test-rust`. Expectations are deliberately independent of VM-to-VM
agreement so a shared compiler regression still fails.
"""

import json
from pathlib import Path
import random
import unittest

from mah.format import format_source
from tests.support import compile_bytes, run_source_and_error


CASES = Path(__file__).parent / "conformance" / "cases.json"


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
                stdout, error = run_source_and_error(case["source"])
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

        def expression(depth):
            if depth == 0 or rng.random() < 0.28:
                value = rng.randrange(0, 10)
                return str(value), value
            left_text, left_value = expression(depth - 1)
            right_text, right_value = expression(depth - 1)
            operator = rng.choice(("+", "-", "*"))
            if operator == "+":
                value = left_value + right_value
            elif operator == "-":
                value = left_value - right_value
            else:
                value = left_value * right_value
            return f"({left_text} {operator} {right_text})", value

        for case_index in range(40):
            with self.subTest(seed=seed, case=case_index):
                expr, expected = expression(3)
                source = f"print({expr})\n"
                formatted = format_source(source)
                expected_output = f"{expected}\n"
                self.assertEqual(run_source_and_error(source), (expected_output, None))
                self.assertEqual(run_source_and_error(formatted), (expected_output, None))
                self.assertEqual(format_source(formatted), formatted)
