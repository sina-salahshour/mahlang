---
title: std:io
order: 11.5
section: Async & system
summary: Read, write, and configure standard streams.
---

# `std:io`

`std:io` reads from stdin and writes to stdout or stderr. It shares its streams with `input()` and `print()`.

```mah
import io from "std:io"

print("Name? ", end: "", flust: true)
let name = try io.read_line() else "friend"
try io.writeln("Hello, " + name + "!") else { print("Could not write the greeting") }
```

| Function | Behavior |
| --- | --- |
| `read_line(prompt = "")` | Read a UTF-8 line and remove its LF or CRLF ending. Flush the prompt before waiting. Throw `EndOfInput` at EOF. |
| `read_all()` | Read UTF-8 text through EOF and preserve line endings. |
| `read_bytes(max_bytes)` | Read up to the requested byte count. A read may return fewer bytes. An empty result means EOF or a zero-byte request. |
| `write(text, stream = Stream.Stdout)` | Write text. |
| `writeln(text, stream = Stream.Stdout)` | Write text followed by a newline. |
| `write_bytes(data, stream = Stream.Stdout)` | Write a `Bytes` value without encoding it. |
| `flush(stream = Stream.Stdout)` | Flush the current VM's pending output and the underlying stream. |
| `flush_all()` | Flush the current VM's stdout and stderr. |
| `set_buffering(stream, mode)` | Flush existing output and configure buffering for the whole run. |
| `get_buffering(stream)` | Return the selected buffering mode for an output stream. |
| `is_terminal(stream)` | Check whether a standard stream is connected to a terminal. |
| `discard_pending_input()` | Discard unread terminal input. |
| `with_raw_input(action)` | Run an action with terminal line editing and echo disabled. Restore the terminal when the action returns or throws. |

`Stream` has three variants, `Stdin`, `Stdout`, and `Stderr`. Use stdout or stderr for writes, flushing, and buffering configuration.

`Buffering.Unbuffered` flushes each write. `Buffering.LineBuffered` flushes completed lines. `Buffering.BlockBuffered` flushes when the buffer reaches 8 KiB. Explicit flushing, a stdin prompt, and VM exit also flush pending output as applicable. Before configuration, stdout groups writes into lines and also flushes at scheduler waits. Stderr defaults to unbuffered output.

Reads are queued in request order and can be detached to let other tasks run. A byte count must be a whole number from 0 to 2147483647.

Stream failures throw `IoError`, which provides `kind`, `op`, and `description`. Terminal input discard and raw mode require POSIX terminal stdin and reject calls while a read is pending. A raw-mode action should use `read_bytes()` for individual keystrokes.

`std:io` and an explicit `flust` keyword on `print` require a MAHC 1.23 runtime.
