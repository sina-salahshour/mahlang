"""Contract inventory for observable errors and CLI entry points."""

from functools import cache
from pathlib import Path
import re

from mah.bytecode.format import BUILTIN_TYPES_V4, NATIVE_SINCE_MINOR
from mah.cli.main import _build_arg_parser

ROOT = Path(__file__).resolve().parents[1]
LLVM_MAIN = "runtime-llvm/src/main.rs"
PYTHON_CLI = "mah/cli/main.py"
RUST_CLI = "runtime/src/main.rs"
PYTHON_VM = "mah/code_interpreter.py"
RUST_VM = "runtime/src/vm/exec.rs"

# Cross-instruction and host errors that have no single ErrorKind declaration.
ERROR_SURFACES = {
    "artifact_read": (0, "missing unreadable path exit=2", "test_rust_vm"),
    "artifact_format": (0, "malformed unsupported file exit=2 no-execution", "test_bytecode"),
    "native_link": (0, "unknown-name arity-mismatch load-time exit=2", "test_bytecode"),
    "numeric_domain": (0, "range precision division-by-zero operand-type", "test_operators"),
    "argument_binding": (1, "missing extra duplicate unknown keyword-only rest-default receiver", "test_kwargs"),
    "index_and_slice": (0, "negative fractional out-of-range missing-key slice-bound invalid-key", "test_collections"),
    "checked": (4, "throws-clause catch-all type/variant-match rethrow", "test_errors"),
    "throw_value": (4, "Error-trait invalid-value caught uncaught nested-handler", "test_errors"),
    "defer": (4, "scope-exit LIFO normal exceptional replacement-error", "test_defer"),
    "task_failure": (4, "await-rethrow unobserved-detach error-value stack", "test_async"),
    "cancel": (11, "pending settled timer cancellation timeout", "test_async"),
    "input_eof": (0, "legacy-InputError async-EndOfInput stdout-flush", "test_input"),
    "filesystem": (12, "not-found permission invalid-encoding invalid-handle", "test_stdlib"),
    "process": (13, "spawn-failure nonzero-status invalid-environment capture", "test_stdlib"),
    "socket": (18, "dns bind read write close tls timeout EOF", "test_socket"),
    "http": (18, "protocol client/server timeout connection/stream", "test_http"),
    "thread": (21, "join canceled-job full/closed-queue closed-channel deadlock", "test_threads"),
    "transaction": (21, "refused-operation abort restart retry", "test_threads"),
    "position": (0, "DEBUG file line column release-without-debug source-import-name", "test_errors"),
    "backtrace": (4, "nested-call await defer uncaught custom-message frame-order", "test_errors"),
    "test_outcome": (0, "OK FAIL SKIP compile-time runtime-error timeout", "test_mah_test"),
}

CLI_HOST_MODES = {
    "program_args": ("JIT AOT path remainder -- argument-order", "test_stdlib"),
    "program_env": ("JIT AOT inherited environment process.env fallback-env", "test_stdlib"),
    "bundle_launch": ("AOT Linux/x86-64 native-image fallback-only no-installed-VM", "test_rust_vm"),
    "bundle_cache": ("AOT cold warm missing unwritable extraction concurrent-start", "test_rust_vm"),
    "bundle_image": ("AOT image-discovery ABI-version bytecode-size bytecode-content mismatch missing-image", "test_rust_vm"),
    "bundle_platform": ("AOT OS architecture mismatch exit=126", "test_rust_vm"),
    "project_targets": ("manifest VM-selection target-profile runtime-override bundle-runtime", "test_project"),
}
ERROR_NATIVE = {
    "async.TimeoutError": "time.cancel",
    "bytes.BytesError": "bytes.new",
    "fs.FsError": "fs.read_text",
    "io.IoError": "io.stream_read_line",
    "http.HttpError": "socket.connect",
    "http.WireError": "socket.connect",
    "prelude.EndOfInput": "io.read_line",
    "prelude.ThreadError": "thread.spawn",
    "process.ProcessError": "process.run",
    "reflect.ReflectError": "reflect.type_of",
    "regex.RegexError": "regex.find",
    "socket.SocketError": "socket.connect",
    "time.TimeError": "time.now_ms",
    "url.UrlError": "value.type_name",
}


@cache
def standard_error_types():
    types = {}
    for path in sorted((ROOT / "mah/std").rglob("*.mh")):
        if path.name.endswith(".test.mh"):
            continue
        text = path.read_text(encoding="utf-8")
        for name in re.findall(r"^impl\s+Error\s+for\s+(\w+)\b", text, re.MULTILINE):
            if name == "RuntimeError":
                continue  # The type and its variants are implicit in the MAHC format.
            type_match = re.search(rf"^(?:export\s+)?(struct|enum)\s+{name}\b", text, re.MULTILINE)
            if type_match is None:
                raise ValueError(f"{path}: missing local declaration for Error implementation {name}")
            types[f"{path.stem}.{name}"] = (path.relative_to(ROOT).as_posix(), type_match[1])
    return types


def toolchain_arguments():
    parser = _build_arg_parser()
    subcommands = next(action.choices for action in parser._actions if action.dest == "command")
    for command, subparser in subcommands.items():
        if command not in {"build", "dis"} and all(action.dest != "vm" for action in subparser._actions):
            continue
        for action in subparser._actions:
            options = ",".join(action.option_strings) or f"<{action.dest}>"
            arguments = [options]
            if action.nargs is not None:
                arguments.append(f"nargs={action.nargs}")
            if action.choices:
                arguments.append("choices=" + ",".join(map(str, action.choices)))
            yield f"cli.toolchain.{command}.{action.dest}", (0, None, tuple(arguments))


def llvm_commands():
    text = (ROOT / LLVM_MAIN).read_text(encoding="utf-8").split("fn main() -> ExitCode", 1)[1]
    command_arms = re.findall(
        r'^(?:        (#\[cfg\([^\n]*\)\])\n)?        (\[.*?\]) if ([^\n]+?) =>',
        text, re.MULTILINE,
    )
    for feature, pattern, guard in command_arms:
        if feature not in {"", '#[cfg(feature = "jit")]'}:
            raise ValueError(f"unclassified LLVM CLI configuration: {feature}")
        modes = "JIT" if feature else "JIT+AOT"
        commands = re.findall(r'\b(?:cmd|flag) == "([^"]+)"', guard)
        if not commands:
            raise ValueError(f"unclassified LLVM CLI match guard: {guard}")
        if commands[0] == "run" and len(commands) == 2:
            command, flag = commands
            yield f"cli.llvm.{command}.{flag.removeprefix('--')}", (0, None, (modes, flag, pattern.replace(" ", "")))
        else:
            for command in commands:
                yield f"cli.llvm.{command.removeprefix('--')}", (0, None, (modes, command, pattern.replace(" ", "")))


def environment_variables():
    for path in ("mah/llvm_vm.py", LLVM_MAIN, "mah/bytecode/bundle.py"):
        text = (ROOT / path).read_text(encoding="utf-8")
        names = re.findall(r'(?:var_os\(|environ\.get\(|env\.get\(|env\[)"([A-Z_]+)"', text)
        if path.endswith("bundle.py"):
            shell_names = re.findall(r'\$\{\{?([A-Z_]+)(?:[:-]|\})|\$(HOME)\b', text)
            names.extend(first or second for first, second in shell_names)
        for name in sorted(set(names)):
            yield f"cli.env.{name}", path


def expected_rows():
    variants = dict(BUILTIN_TYPES_V4)["RuntimeError"]
    enum = (ROOT / "runtime/src/vm/error.rs").read_text(encoding="utf-8").split("pub enum ErrorKind {", 1)[1]
    rust_kinds = re.findall(r"^    (\w+),$", enum.split("}", 1)[0], re.MULTILINE)
    if {kind for kind, _ in variants} != set(rust_kinds):
        raise ValueError("the Python RuntimeError variants and Rust ErrorKind differ")
    return {
        **{f"error.kind.{kind}": (4, None, fields) for kind, fields in variants},
        **{f"error.surface.{name}": (minor, None, shape.split())
           for name, (minor, shape, _) in ERROR_SURFACES.items()},
        **{f"error.std.{name}": (max(4, NATIVE_SINCE_MINOR.get(ERROR_NATIVE.get(name), 0)), None,
                                (kind, "Error.message"))
           for name, (_, kind) in standard_error_types().items()},
        **dict(toolchain_arguments()),
        **dict(llvm_commands()),
        **{f"cli.mode.{name}": (0, None, shape.split())
           for name, (shape, _) in CLI_HOST_MODES.items()},
        "cli.llvm.usage": (0, None, ("JIT+AOT", "invalid-arguments", "exit=2")),
        **{identity: (0, None, ("environment-variable",)) for identity, _ in environment_variables()},
    }


def references(identity):
    match identity.split("."):
        case ["error", "kind", _]:
            return ["mah/bytecode/format.py::BUILTIN_TYPES_V4", "runtime/src/vm/error.rs::ErrorKind", PYTHON_VM, RUST_VM]
        case ["error", "std", module, name]:
            path, _ = standard_error_types()[f"{module}.{name}"]
            return [f"{path}::{name}", PYTHON_VM, RUST_VM]
        case ["error", "surface", "artifact_format" | "native_link"]:
            return ["mah/bytecode/decode.py::decode", "runtime/src/decode.rs::decode", "runtime/src/vm/link.rs::link"]
        case ["error", "surface", _]:
            return [PYTHON_VM, RUST_VM, "docs/ERRORS.md"]
        case ["cli", "toolchain", *_]:
            return [f"{PYTHON_CLI}::_build_arg_parser", "mah/llvm_vm.py"]
        case ["cli", "mode", name] if name.startswith("bundle"):
            return ["mah/bytecode/bundle.py::_stub", "mah/llvm_vm.py::bundle_payload", "runtime-llvm/src/aot.rs"]
        case ["cli", "mode", _]:
            return [PYTHON_CLI, RUST_CLI, "mah/llvm_vm.py"]
        case ["cli", "env", _]:
            return sorted({path for key, path in environment_variables() if identity == key})
        case ["cli", "llvm", *_]:
            return [f"{LLVM_MAIN}::main", PYTHON_CLI, RUST_CLI]
        case _:
            raise ValueError(f"unknown surface: {identity}")


def reference_fixtures(identity):
    match identity.split("."):
        case ["error", "kind", "InputError"]:
            module = "test_input"
        case ["error", "kind", _]:
            module = "test_errors"
        case ["error", "surface", name]:
            module = ERROR_SURFACES[name][2]
        case ["error", "std", module, _]:
            module = {"async": "test_async", "prelude": "test_input", "socket": "test_socket",
                      "http": "test_http", "thread": "test_threads", "test": "test_mah_test",
                      "bytes": "test_bytes", "reflect": "test_reflection"}.get(module, "test_stdlib")
        case ["cli", "mode", name]:
            module = CLI_HOST_MODES[name][1]
        case ["cli", "toolchain" | "llvm", "test", *_]:
            module = "test_mah_test"
        case ["cli", "toolchain", "build", *_]:
            module = "test_project"
        case _:
            module = "test_rust_vm"
    return (f"tests.{module}",)
