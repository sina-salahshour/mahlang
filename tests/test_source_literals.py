"""Source literal compatibility and diagnostics through the front end."""

import subprocess
import sys
import unittest
from decimal import InvalidOperation
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from mah.cli.main import main
from mah.compiler.driver import compile_to_program
from mah.format import FormatError, format_source
from mah.lsp.analysis import get_diagnostics, make_range
from tests.support import parse_source, run_file, run_source


class DecimalLiteralTests(unittest.TestCase):
    def test_unicode_decimal_digits_in_expressions_and_range_patterns(self):
        source = """
        print(۱۲۳, ١٢.٥)
        print(match -2 { -۳..=-۱ => { "negative" } _ => { "other" } })
        """
        self.assertEqual(run_source(source), "123 12.5\nnegative\n")

    def test_non_decimal_digit_diagnostics_and_recovery(self):
        source = "print(²)\nprint(12²3)\nprint(1.²)\nprint(۱۲۳)"
        program, parser = parse_source(source)
        self.assertEqual(len(program), 4)
        self.assertEqual(program[-1].args[0].value, 123)
        diagnostics = get_diagnostics(source)
        self.assertEqual(len(diagnostics), 3)
        for line, column, diagnostic in zip(range(3), (6, 8, 8), diagnostics):
            self.assertIn("Expected a decimal digit, found '²'", diagnostic["message"])
            self.assertEqual(diagnostic["range"], {
                "start": {"line": line, "character": column},
                "end": {"line": line, "character": column + 1},
            })

    def test_cli_reports_a_source_error_for_run_build_and_check(self):
        with TemporaryDirectory() as work:
            path = Path(work) / "digits.mh"
            path.write_text("print(²)\n", encoding="utf-8")
            for command in ("run", "build", "check"):
                with self.subTest(command=command):
                    result = subprocess.run(
                        [sys.executable, "-m", "mah", command, path],
                        capture_output=True, text=True, timeout=15,
                    )
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(result.stderr, "error: Expected a decimal digit, found '²' at position #1:7\n")
            self.assertFalse(path.with_suffix(".mahc").exists())

    def test_unexpected_host_error_keeps_its_original_exception(self):
        error = InvalidOperation([InvalidOperation])
        with TemporaryDirectory() as work:
            path = Path(work) / "valid.mh"
            path.write_text("print(1)\n", encoding="utf-8")
            with patch("mah.cli.main.compile_to_bytes", side_effect=error):
                with self.assertRaises(InvalidOperation) as caught:
                    main(["run", str(path)])
        self.assertIs(caught.exception, error)


class UnicodeLiteralTests(unittest.TestCase):
    def test_scalar_and_surrogate_pair_have_the_same_value(self):
        source = r'''
        print("😀" == "\U0001F600", "😀" == "\uD83D\uDE00")
        print("\uD83D\uDE00".len(), "فارسی\u0021")
        print(match "😀" { "\uD83D\uDE00" => { "emoji" } _ => { "other" } })
        '''
        expected = "true true\n1 فارسی!\nemoji\n"
        self.assertEqual(run_source(source), expected)
        self.assertEqual(run_source(format_source(source)), expected)

    def test_existing_short_hex_octal_and_unknown_escapes(self):
        source = r'''print("\101\x42\u0043", "a\tb", "\"", "\\", "\q", "\€")'''
        self.assertEqual(run_source(source), 'ABC a\tb " \\ \\q \\€\n')
        self.assertEqual(run_source('print("a\\\nb")'), "ab\n")

    def test_errors_highlight_escape_spans_in_utf16(self):
        for escape, message in (
            (r"\uD800", "Isolated Unicode surrogate escape"),
            (r"\uDE00", "Isolated Unicode surrogate escape"),
            (r"\uD83D\u0041", "Isolated Unicode surrogate escape"),
            (r"\U00110000", "Unicode escape is above U+10FFFF"),
            (r"\u12", "Expected 4 hex digits"),
            (r"\xG1", "Expected 2 hex digits"),
        ):
            with self.subTest(escape=escape):
                source = f'print("😀متن{escape}")\nprint(42)'
                start = source.index("\\")
                length = 6 if escape.startswith(r"\uD83D") else len(escape)
                diagnostics = get_diagnostics(source)
                self.assertEqual(len(diagnostics), 1)
                self.assertIn(message, diagnostics[0]["message"])
                self.assertEqual(diagnostics[0]["range"], {
                    "start": {"line": 0, "character": 12},
                    "end": {"line": 0, "character": 12 + length},
                })
                with self.assertRaises(SyntaxError) as caught:
                    compile_to_program(text=source)
                self.assertIn(message, str(caught.exception))
                self.assertIn(f"#1:{start + 1}", str(caught.exception))

    def test_raw_surrogate_in_editor_buffer_reports_a_span(self):
        source = 'print("\ud800")'
        (diagnostic,) = get_diagnostics(source)
        self.assertIn("Isolated Unicode surrogate", diagnostic["message"])
        self.assertEqual(diagnostic["range"], make_range(source, 7, 8))

    def test_range_pattern_and_test_name_share_the_decoder(self):
        source = r'match "a" { "a"..="\u12" => { 1 } }'
        with self.assertRaisesRegex(SyntaxError, "Expected 4 hex digits"):
            compile_to_program(text=source)
        with self.assertRaisesRegex(SyntaxError, "Isolated Unicode surrogate escape"):
            compile_to_program(text=r'test "\uD800" {}', test=True)

    def test_import_literals_share_the_decoder(self):
        with TemporaryDirectory() as work:
            path = Path(work) / "main.mh"
            (path.parent / "فارسی😀.mh").write_text("export let value = 42\n", encoding="utf-8")
            for name in ("فارسی😀.mh", r"فارسی\uD83D\uDE00.mh"):
                with self.subTest(name=name):
                    path.write_text(f'import "{name}"\nprint(value)\n', encoding="utf-8")
                    self.assertEqual(run_file(str(path)), "42\n")

        source = r'import "فارسی\uD800.mh"'
        start = source.index("\\")
        (diagnostic,) = get_diagnostics(source)
        self.assertIn("Isolated Unicode surrogate escape", diagnostic["message"])
        self.assertEqual(diagnostic["range"], make_range(source, start, start + 6))
        with self.assertRaisesRegex(FormatError, "Isolated Unicode surrogate escape"):
            format_source(source)
