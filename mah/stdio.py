"""Standard streams shared by the VMs of one run."""

from __future__ import annotations

from collections import deque
import os
import queue
import sys
import threading
from decimal import Decimal

from .runtime_values import BytesValue, MahRuntimeError, NONE_VALUE, PromiseInstance, VectorValue

try:
    import termios
    import tty
except ImportError:
    termios = tty = None


HOST_ERRORS = (OSError, ValueError)
if termios is not None:
    HOST_ERRORS += (termios.error,)

BLOCK_SIZE = 8192
MAX_READ = 2**31 - 1


class StreamError(Exception):
    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


def result(value=NONE_VALUE):
    return VectorValue([True, value])


def failure(kind: str, message: str):
    return VectorValue([False, kind, message])


def is_terminal(stream):
    try:
        return stream.isatty()
    except (OSError, ValueError):
        return False


class Output:
    """Keep each VM's partial line together while serializing host writes."""

    def __init__(self, lock, name):
        self.lock = lock
        self.name = name
        self.mode = "default"
        self.pending = {}
        self.sizes = {}

    @property
    def stream(self):
        return getattr(sys, self.name)

    def buffering(self):
        with self.lock:
            if self.mode != "default":
                return self.mode
            return "line" if self.name == "stdout" else "unbuffered"

    def set_buffering(self, mode):
        with self.lock:
            for vm_id in sorted(self.pending):
                self._drain(vm_id)
            self.stream.flush()
            self.mode = mode

    def _emit(self, data):
        if isinstance(data, bytes):
            binary = getattr(self.stream, "buffer", None)
            if binary is None:
                raise StreamError("unsupported", "stream does not support binary output")
            self.stream.flush()
            binary.write(data)
        else:
            self.stream.write(data)

    def _drain(self, vm_id):
        pieces = self.pending.get(vm_id)
        if pieces is None:
            return
        while pieces:
            self._emit(pieces.popleft())
        del self.pending[vm_id]
        self.sizes.pop(vm_id, None)

    def _append(self, vm_id, data):
        if data:
            self.pending.setdefault(vm_id, deque()).append(data)

    def write_locked(self, vm_id, data):
        if not data:
            return
        if isinstance(data, bytes) and getattr(self.stream, "buffer", None) is None:
            raise StreamError("unsupported", "stream does not support binary output")
        if self.mode == "unbuffered" or (self.mode == "default" and self.name == "stderr"):
            self._emit(data)
            self.stream.flush()
            return
        if self.mode == "block":
            self._append(vm_id, data)
            size = self.sizes.get(vm_id, 0) + len(data if isinstance(data, bytes) else data.encode("utf-8"))
            self.sizes[vm_id] = size
            if size >= BLOCK_SIZE:
                self._drain(vm_id)
                self.stream.flush()
            return
        newline = b"\n" if isinstance(data, bytes) else "\n"
        cut = data.rfind(newline) + 1
        if cut:
            self._append(vm_id, data[:cut])
            self._drain(vm_id)
            if self.mode == "line":
                self.stream.flush()
        self._append(vm_id, data[cut:])

    def flush(self, vm_id, *, implicit=False):
        with self.lock:
            if implicit and self.mode != "default":
                return
            self._drain(vm_id)
            self.stream.flush()


class VmOutput:
    def __init__(self, vt, output):
        self.vt = vt
        self.output = output

    def write(self, data):
        rt = self.vt.rt
        with rt.stdout_lock:
            if rt.stopped and self.vt.pool is not None:
                from .thread_runtime import Abandoned
                raise Abandoned()
            self.output.write_locked(self.vt.vm_id, data)

    def flush(self, *, implicit=False):
        self.output.flush(self.vt.vm_id, implicit=implicit)


class StdinReader:
    """Serialize line, text, and byte requests through one reader."""

    def __init__(self):
        self.lock = threading.Lock()
        self.requests = None
        self.pending = 0
        self.raw = None

    def request(self, done, promise, operation="legacy_line", limit=0):
        with self.lock:
            if self.requests is None:
                self.requests = queue.Queue()
                threading.Thread(target=self._worker, args=(sys.stdin,), daemon=True).start()
            self.pending += 1
            self.requests.put((done, promise, operation, limit))

    def _worker(self, stream):
        while (request := self.requests.get()) is not None:
            done, promise, operation, limit = request
            try:
                payload = self._read(stream, operation, limit)
            except StreamError as error:
                payload = failure(error.kind, str(error)) if operation != "legacy_line" else None
            except UnicodeError:
                payload = failure("invalid_utf8", "input is not valid UTF-8") if operation != "legacy_line" else None
            except (OSError, ValueError):
                payload = failure("other", "could not read stdin") if operation != "legacy_line" else None
            with self.lock:
                self.pending -= 1
                done.put((promise, "line" if operation == "legacy_line" else "value", payload))

    @staticmethod
    def _read(stream, operation, limit):
        reading_line = operation in ("line", "legacy_line")
        binary = getattr(stream, "buffer", None)
        if termios is not None and is_terminal(stream):
            # Leave unread terminal bytes in the kernel so tcflush can discard them.
            fd = stream.fileno()
            if reading_line:
                data = bytearray()
                while (char := os.read(fd, 1)):
                    data.extend(char)
                    if char == b"\n":
                        break
                data = bytes(data)
            elif operation == "bytes":
                data = os.read(fd, min(limit, BLOCK_SIZE)) if limit else b""
            else:
                data = bytearray()
                while (chunk := os.read(fd, BLOCK_SIZE)):
                    data.extend(chunk)
                data = bytes(data)
        elif operation == "bytes":
            if binary is None:
                raise StreamError("unsupported", "stream does not support binary input")
            data = binary.read1(min(limit, BLOCK_SIZE)) if limit else b""
        else:
            source = binary if binary is not None else stream
            data = source.readline() if reading_line else source.read()
        if operation == "bytes":
            return result(BytesValue(data))
        text = data.decode("utf-8") if isinstance(data, bytes) else data
        if not reading_line:
            return result(text)
        if not text:
            return None if operation == "legacy_line" else failure("end_of_input", "end of input")
        if text.endswith("\n"):
            text = text[:-1].removesuffix("\r")
        return text if operation == "legacy_line" else result(text)

    def _terminal(self):
        if termios is None:
            raise StreamError("unsupported", "terminal control is unavailable on this platform")
        if not is_terminal(sys.stdin):
            raise StreamError("not_terminal", "stdin is not a terminal")
        if self.pending:
            raise StreamError("busy", "a stdin read is pending")
        return sys.stdin.fileno()

    def discard(self):
        with self.lock:
            fd = self._terminal()
            termios.tcflush(fd, termios.TCIFLUSH)

    def enter_raw(self):
        with self.lock:
            if self.raw is not None:
                raise StreamError("busy", "stdin is already in raw mode")
            fd = self._terminal()
            settings = termios.tcgetattr(fd)
            tty.setraw(fd, termios.TCSANOW)
            self.raw = (fd, settings)

    def leave_raw(self):
        with self.lock:
            if self.raw is not None:
                fd, settings = self.raw
                termios.tcsetattr(fd, termios.TCSANOW, settings)
                self.raw = None

    def stop(self):
        try:
            self.leave_raw()
        except HOST_ERRORS:
            pass
        with self.lock:
            if self.requests is not None:
                self.requests.put(None)


def _output(ctx, name):
    if name not in ("stdout", "stderr"):
        raise StreamError("invalid_stream", "expected stdout or stderr")
    return ctx.thread.out if name == "stdout" else ctx.thread.err


def _call(operation, ctx, args):
    if operation == "is_terminal":
        (name,) = args
        return is_terminal(getattr(sys, name)) if name in ("stdin", "stdout", "stderr") else False
    if operation in ("line", "text", "bytes"):
        promise = PromiseInstance()
        limit = 0
        if operation == "bytes":
            (limit,) = args
            if not isinstance(limit, Decimal) or not 0 <= limit <= MAX_READ or limit % 1:
                promise.resolve(failure("invalid_limit", "max_bytes must be a whole number from 0 to 2147483647"))
                return promise
        elif operation == "line":
            (prompt,) = args
            if not isinstance(prompt, str):
                promise.resolve(failure("invalid_data", "prompt must be a String"))
                return promise
            try:
                if prompt:
                    ctx.stdout.write(prompt)
                ctx.stdout.flush()
            except HOST_ERRORS:
                promise.resolve(failure("other", "could not write or flush stdout"))
                return promise
        ctx.io.read_line(promise, operation, int(limit))
        return promise
    try:
        if operation in ("discard", "enter_raw", "leave_raw"):
            getattr(ctx.thread.rt.stdin, operation)()
            return result()
        out = _output(ctx, args[0])
        if operation == "write":
            data = args[1]
            if not isinstance(data, (str, BytesValue)):
                return failure("invalid_data", "expected String or Bytes")
            out.write(bytes(data.data) if isinstance(data, BytesValue) else data)
        elif operation == "flush":
            out.flush()
        elif operation == "set_buffering":
            mode = args[1]
            if mode not in ("unbuffered", "line", "block"):
                return failure("invalid_mode", "invalid buffering mode")
            out.output.set_buffering(mode)
        elif operation == "get_buffering":
            return result(out.output.buffering())
        return result()
    except StreamError as error:
        return failure(error.kind, str(error))
    except HOST_ERRORS:
        return failure("other", "standard stream operation failed")


def print_flush(ctx, args):
    (enabled,) = args
    if not isinstance(enabled, bool):
        raise MahRuntimeError("print: flust must be a Bool", kind="TypeMismatch")
    if enabled:
        try:
            ctx.stdout.flush()
        except HOST_ERRORS:
            raise MahRuntimeError("print: could not flush stdout", kind="InputError") from None
    return NONE_VALUE


def _native(operation):
    def invoke(ctx, args):
        return _call(operation, ctx, args)
    return invoke


NATIVES = {
    "io.print_flush": (1, print_flush),
    "io.stream_write": (2, _native("write")),
    "io.stream_flush": (1, _native("flush")),
    "io.stream_set_buffering": (2, _native("set_buffering")),
    "io.stream_get_buffering": (1, _native("get_buffering")),
    "io.stream_is_terminal": (1, _native("is_terminal")),
    "io.stream_discard": (0, _native("discard")),
    "io.stream_read_line": (1, _native("line")),
    "io.stream_read_all": (0, _native("text")),
    "io.stream_read_bytes": (1, _native("bytes")),
    "io.stream_enter_raw": (0, _native("enter_raw")),
    "io.stream_leave_raw": (0, _native("leave_raw")),
}
