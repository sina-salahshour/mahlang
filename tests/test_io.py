"""Standard stream behavior, including visibility before a program exits."""

import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import unittest

from mah.bytecode.decode import decode
from tests.support import compile_bytes, run_source, run_source_and_error

try:
    import pty
    import termios
except ImportError:
    pty = termios = None


IMPORT = 'import io from "std:io"\n'


class StandardIOTests(unittest.TestCase):
    def command(self, source, directory):
        path = Path(directory) / "stdio.mahc"
        path.write_bytes(compile_bytes(text=IMPORT + source))
        return [sys.executable, "-m", "mah", "runc", "--vm", os.getenv("MAH_TEST_VM", "python"), str(path)]

    def test_print_flust_requires_bool_and_gates_the_artifact(self):
        old = decode(compile_bytes(text='print("hello")'))
        new = decode(compile_bytes(text='print("hello", flust: false)'))
        self.assertLess(old.minor, new.minor)
        self.assertEqual(new.minor, 23)
        _, error = run_source_and_error('print("hello", flust: 1)')
        self.assertIn("flust must be a Bool", str(error))

    def test_read_line_shares_input_and_read_all_preserves_endings(self):
        source = IMPORT + '''
            print(input())
            print(io.read_line("next? "))
            print(io.read_all(), end: "")
            print(try io.read_line() else "(EOF)")
        '''
        self.assertEqual(run_source(source, stdin="a\r\nb\r\nc\r\nd\n"), "a\nnext? b\nc\r\nd\n(EOF)\n")

    def test_checked_errors_for_invalid_stream_operations(self):
        source = IMPORT + '''
            try { io.flush(io.Stream.Stdin) } catch { e: io.IoError => { print(e.kind) } }
            try { io.discard_pending_input() } catch { e: io.IoError => { print(e.kind) } }
            try { io.read_bytes(1.5) } catch { e: io.IoError => { print(e.kind) } }
        '''
        terminal_failure = "not_terminal" if os.name == "posix" else "unsupported"
        self.assertEqual(run_source(source), f"invalid_stream\n{terminal_failure}\ninvalid_limit\n")

    def test_binary_and_text_share_stdin_and_stdout(self):
        source = '''
            let header = io.read_line()
            let first = io.read_bytes(0)
            if first.len() != 0 { throw EndOfInput {} }
            io.write(header + "|")
            io.write_bytes(io.read_bytes(2))
            io.writeln(io.read_line(), io.Stream.Stderr)
            io.flush_all()
        '''
        with tempfile.TemporaryDirectory() as directory:
            result = subprocess.run(self.command(source, directory), input=b"head\n\xff\x00tail\r\n",
                                    capture_output=True, timeout=10)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b"head|\xff\0", b"tail\n"))

    @unittest.skipUnless(os.name == "posix", "uses select on subprocess pipes")
    def test_print_flust_releases_block_buffered_output_while_vm_waits(self):
        source = '''
            io.set_buffering(io.Stream.Stdout, io.Buffering.BlockBuffered)
            print("waiting", end: "", flust: false)
            io.writeln("ready", io.Stream.Stderr)
            io.read_bytes(1)
            print(flust: true, end: "")
            io.read_bytes(1)
        '''
        with tempfile.TemporaryDirectory() as directory:
            with subprocess.Popen(self.command(source, directory), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, bufsize=0) as process:
                try:
                    self.assertTrue(select.select([process.stderr], [], [], 5)[0])
                    self.assertEqual(process.stderr.readline(), b"ready\n")
                    self.assertFalse(select.select([process.stdout], [], [], 0)[0])
                    process.stdin.write(b"x")
                    self.assertTrue(select.select([process.stdout], [], [], 5)[0])
                    self.assertEqual(os.read(process.stdout.fileno(), 7), b"waiting")
                    self.assertIsNone(process.poll())
                    _, error = process.communicate(b"x", timeout=5)
                    self.assertEqual((process.returncode, error), (0, b""))
                finally:
                    if process.poll() is None:
                        process.kill()

    @unittest.skipIf(pty is None, "requires a POSIX pseudoterminal")
    def test_terminal_discard_and_raw_input_restore(self):
        source = '''
            print(io.is_terminal(io.Stream.Stdin), flust: true)
            io.read_line()
            io.discard_pending_input()
            let byte = try { io.with_raw_input(fn() {
                print("raw", flust: true)
                let data = io.read_bytes(1)
                print(data[0], flust: true)
                throw EndOfInput {}
            }) } catch { _: EndOfInput => { "restored" } }
            print(byte, flust: true)
        '''
        master, slave = pty.openpty()
        try:
            original = termios.tcgetattr(slave)
            with tempfile.TemporaryDirectory() as directory:
                with subprocess.Popen(self.command(source, directory), stdin=slave, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, bufsize=0) as process:
                    try:
                        self.assertTrue(select.select([process.stdout], [], [], 5)[0])
                        self.assertEqual(process.stdout.readline(), b"true\n")
                        os.write(master, b"first\nstale\n")
                        self.assertTrue(select.select([process.stdout], [], [], 5)[0])
                        self.assertEqual(process.stdout.readline(), b"raw\n")
                        self.assertFalse(termios.tcgetattr(slave)[3] & termios.ICANON)
                        self.assertFalse(select.select([process.stdout], [], [], 0.05)[0])
                        os.write(master, b"!")
                        output, error = process.communicate(timeout=5)
                        self.assertEqual((process.returncode, output, error), (0, b"33\nrestored\n", b""))
                        self.assertEqual(termios.tcgetattr(slave), original)
                    finally:
                        if process.poll() is None:
                            process.kill()
        finally:
            os.close(master)
            os.close(slave)
