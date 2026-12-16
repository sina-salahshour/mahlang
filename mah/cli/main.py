#!/usr/bin/env python3
import argparse
import os
import re
import shlex
import sys

from .. import llvm_vm, rust_vm
from ..bytecode import bundle
from ..bytecode.decode import decode
from ..bytecode.disasm import disassemble
from ..bytecode.format import SHEBANG, MahcFormatError
from ..bytecode.lower import line_col
from ..code_interpreter import ProgramExit, run_bytes
from ..runtime_values import MahRuntimeError
from ..compiler.codegen import Codegen, CodeBuffer
from ..compiler.driver import _format_parser_errors as _driver_format_parser_errors
from ..compiler.driver import compile_to_bytes, format_diagnostic, type_check as run_type_check
from ..compiler.lexer import Lexer
from ..compiler.parser import Parser
from ..compiler.resolve import Resolver
from ..compiler import typecheck
from ..preprocessor import demangle_message, preprocess, source_label
from ..project.init import init_project
from ..project.manifest import MANIFEST_NAME, MahProjectError, check_level_for, find_manifest, load_project

sys.tracebacklimit = 0

_SUBCOMMANDS = {"run", "build", "runc", "dis", "lsp", "init", "format", "check", "test", "install"}


def read_file(file_name):
    try:
        with open(file_name) as f:
            input_str = f.read()
    except FileNotFoundError:
        print(f"Error: file not found '{file_name}'", file=sys.stderr)
        sys.exit(2)
    return input_str


def generate_code(input_str: str, pp) -> CodeBuffer:
    """Front end only (lex -> parse -> resolve -> codegen), stopping short
    of `mah/bytecode/lower.py` -- kept for `tests/test_error_recovery.py`,
    which inspects the raw `CodeBuffer` IR directly. `mah build`/`mah run`
    go through `mah.compiler.driver.compile_to_program`/`compile_to_bytes`
    instead (which do lower all the way to a `Program`)."""
    lexer = Lexer(input_str)
    parser = Parser(lexer)
    program = parser.parse_program()

    if parser.errors:
        # M6: the parser is forgiving (it recovers and keeps going so a
        # tool -- the LSP -- can report every syntax mistake in one pass),
        # but `mah build`/`run` still refuse outright to build/execute a
        # program with any parse error, collected or not -- see
        # docs/_archive/V2_DESIGN.md's M6 milestone. Fold every collected error into
        # one SyntaxError message (each position already substituted with
        # its real file#line:col label) so it composes with the single-
        # exception handling `main()`'s outer `except` block already does.
        raise SyntaxError(_format_parser_errors(pp, parser.errors))

    resolver = Resolver(prelude_start=pp.prelude_start, pp=pp)
    resolver.resolve_program(program)

    codegen = Codegen(resolver.global_frame, pp)
    return codegen.generate(program)


def find_error_line(input_str: str, pos: int):
    """1-based `(line, col)` of `pos` in `input_str`. M14: delegates to
    `mah.bytecode.lower.line_col`, which fixes this function's old
    off-by-one column (a token at the very start of a line used to report
    column 2) -- see that function's docstring; DEBUG-section positions and
    compile-time error labels must agree exactly."""
    if pos is None or pos > len(input_str):
        return None
    return line_col(input_str, pos)


def _format_parser_errors(pp, errors: list) -> str:
    """M6: render every collected `parser.errors` entry as one combined
    message with each position resolved to a `#line:col`/`file#line:col`
    label. Delegates to the compile driver's implementation so `run`,
    `build`, and `generate_code` can never format these differently."""
    return _driver_format_parser_errors(pp, errors)

def _location_label(pp, entry_path: str, combined_offset: int) -> str:
    """Render a ``#line:row`` (entry file) or ``file#line:row`` location."""
    path, src_offset = pp.map_to_source(combined_offset)
    line_info = find_error_line(pp.files.get(path, ""), src_offset)
    if not line_info:
        return None
    line, row = line_info
    if path == entry_path:
        return f"#{line}:{row}"
    return f"{source_label(path)}#{line}:{row}"


def _default_mahc_path(source_path: str) -> str:
    root, _ext = os.path.splitext(source_path)
    return root + ".mahc"


def _resolve_project(file_arg: str | None):
    """M15: shared project-mode lookup for `run`/`build` -- `file_arg` is
    `None` (search upward from the current directory) or a directory
    (scoped lookup, no upward search). Loads and validates the manifest,
    then checks the entry file exists (same error either command reports).
    Returns `(project, None)` on success, or `(None, exit_code)` once the
    error has already been printed to stderr."""
    if file_arg is None:
        manifest_path = find_manifest(os.getcwd())
        if manifest_path is None:
            print(
                f"error: no FILE given and no {MANIFEST_NAME} found in {os.getcwd()} or its parents",
                file=sys.stderr,
            )
            return None, 2
    else:
        manifest_path = os.path.join(file_arg, MANIFEST_NAME)
        if not os.path.isfile(manifest_path):
            print(f"error: {file_arg} has no {MANIFEST_NAME}", file=sys.stderr)
            return None, 2

    try:
        project = load_project(manifest_path)
    except MahProjectError as e:
        print(f"error: {e}", file=sys.stderr)
        return None, 2

    if not os.path.isfile(project.entry):
        rel_entry = os.path.relpath(project.entry, project.root)
        print(
            f"error: entry file {rel_entry} (from {manifest_path}) does not exist",
            file=sys.stderr,
        )
        return None, 2

    return project, None


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mah",
        description="The Mah programming language toolchain.",
    )
    subparsers = parser.add_subparsers(dest="command")

    run_parser = subparsers.add_parser(
        "run",
        help="compile and run a .mh file, or the current project's entry point "
             "(program arguments go after '--': mah run FILE -- ARGS...)",
    )
    run_parser.add_argument(
        "file", nargs="?", default=None,
        help="path to the .mh file to run, or a project directory (defaults to the "
             "current project, found by searching upward from the current directory)",
    )
    _add_vm_argument(run_parser)

    build_parser = subparsers.add_parser(
        "build", help="compile a .mh file, or the current project's targets, to .mahc bytecode"
    )
    build_parser.add_argument(
        "file", nargs="?", default=None,
        help="path to the .mh file to compile, or a project directory (defaults to the "
             "current project, found by searching upward from the current directory)",
    )
    build_parser.add_argument(
        "-o", "--out", metavar="PATH",
        help="write the .mahc file to PATH instead of alongside the source file "
             "(single-file mode only)",
    )
    build_parser.add_argument(
        # M15: no `choices=` -- in project mode `--target` names a
        # `[[target]]` entry, not just "debug"/"release"; single-file mode
        # validates the value manually (see main()) so it still only
        # accepts "debug"/"release" there.
        "--target", default=None,
        help="single-file mode: 'debug' (default) includes source positions for runtime "
             "error messages, 'release' omits them; project mode: the name of one "
             "[[target]] entry to build (default: build all of them)",
    )
    bundle_flags = build_parser.add_mutually_exclusive_group()
    bundle_flags.add_argument(
        "--self-contained", action="store_true",
        help="bundle the Rust runtime (mah-vm) into the output, making one executable "
             "file that runs without mah installed (same OS and CPU only)",
    )
    bundle_flags.add_argument(
        "--self-contained-llvm", action="store_true",
        help="compile with LLVM at build time and bundle the native code and fallback (Linux x86-64)",
    )
    build_parser.add_argument(
        "--no-optimize", action="store_true",
        help="skip the compiler optimization pass independently of the build target",
    )
    build_parser.add_argument(
        "--no-ssa", action="store_true",
        help="use the control-flow optimizer without the SSA pass",
    )

    init_parser = subparsers.add_parser(
        "init", help="create a new Mah project (in DIR, or the current directory)"
    )
    init_parser.add_argument("directory", nargs="?", default=".", help="where to create the project")
    init_parser.add_argument("--lib", action="store_true", help="create a library project with src/lib.mh")

    runc_parser = subparsers.add_parser(
        "runc", help="run a compiled .mahc bytecode file (program arguments go after '--': mah runc FILE -- ARGS...)"
    )
    runc_parser.add_argument("file", help="path to the .mahc file to run")
    _add_vm_argument(runc_parser)

    dis_parser = subparsers.add_parser("dis", help="disassemble a .mahc bytecode file")
    dis_parser.add_argument("file", help="path to the .mahc file to disassemble")
    dis_parser.add_argument(
        "-o", "--out", metavar="PATH",
        help="write the disassembly to PATH instead of printing it",
    )

    format_parser = subparsers.add_parser(
        "format", help="rewrite .mh files in the standard layout (only whitespace changes)"
    )
    format_parser.add_argument(
        "paths", nargs="*",
        help="files or directories to format ('-' formats stdin to stdout); defaults to the "
             "current project, or the current directory outside a project",
    )
    format_parser.add_argument(
        "--check", action="store_true",
        help="change nothing; list the files that would change and exit 1 if any would",
    )

    check_parser = subparsers.add_parser(
        "check", help="run the static type checker and print its diagnostics"
    )
    check_parser.add_argument(
        "file", nargs="?", default=None,
        help="path to the .mh file to check, or a project directory (defaults to the "
             "current project, found by searching upward from the current directory)",
    )
    check_parser.add_argument(
        "--level", choices=typecheck.CHECK_LEVELS, default=None,
        help="override the type-check level ([types] check in mah-project.toml; "
             "\"loose\" outside a project)",
    )

    test_parser = subparsers.add_parser(
        "test", help="run the project's tests (every *.test.mh file; see docs/MAH_TEST.md)"
    )
    test_parser.add_argument(
        "filter", nargs="?", default=None,
        help="run only tests whose name, or FILE::NAME, contains this text",
    )
    test_parser.add_argument("--file", default=None, help="run the tests in one .test.mh file")
    test_parser.add_argument(
        "--timeout", type=int, default=None, metavar="MS", help="fail any test that runs longer than this"
    )
    _add_vm_argument(test_parser)

    install_parser = subparsers.add_parser(
        "install",
        help="fetch the project's [dependencies] into .mah/ and write mah-lock.toml (see docs/PACKAGES.md)",
    )
    install_parser.add_argument(
        "directory", nargs="?", default=None,
        help="the project directory (defaults to the current project, found by searching upward)",
    )
    install_parser.add_argument(
        "--frozen", action="store_true",
        help="install exactly what mah-lock.toml says; fail if it's missing or out of date (for CI)",
    )
    install_parser.add_argument(
        "--update", nargs="*", default=None, metavar="NAME",
        help="re-resolve branches, tags and default branches: of the named packages, or of all",
    )

    lsp_parser = subparsers.add_parser("lsp", help="start the Mah language server (speaks LSP over stdio)")
    lsp_parser.add_argument(
        "--version", action="store_true",
        help="print the language server's version and exit",
    )

    return parser


def _add_vm_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--vm", choices=("python", "rust", "llvm"), default=None,
        help="which runtime executes the program: python, rust (mah-vm), or llvm "
             "(mah-llvm; build with 'make llvm')",
    )


def main(argv: list[str] | None = None) -> int:
    """CLI entry point -- see bin/mah (installed) and mah/__main__.py
    (`python -m mah`, e.g. from a repo checkout) for how this gets
    invoked.

    Preserves the old CLI's UX: a bare file argument with no subcommand
    word is shorthand -- `mah foo.mh` for `mah run foo.mh`, `mah foo.mahc`
    for `mah runc foo.mahc` -- only kicking in when the first token isn't a
    known subcommand name or a help/version flag, so it never shadows
    `mah run ...` etc. (Known, accepted limitation: a real file literally
    named `run`/`build`/`runc`/`dis`/`lsp` can't be run via this shorthand
    -- use `mah run ./run` instead.)
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] not in _SUBCOMMANDS and argv[0] not in ("-h", "--help", "--version"):
        shorthand = "runc" if argv[0].endswith(".mahc") else "run"
        argv = [shorthand, *argv]

    # M36: everything after the first `--` of `run`/`runc` is the program's
    # own arguments (`process.args()`), split off before argparse sees it.
    program_args: list[str] = []
    if argv and argv[0] in ("run", "runc") and "--" in argv:
        cut = argv.index("--")
        argv, program_args = argv[:cut], argv[cut + 1:]

    parser = _build_arg_parser()
    args = parser.parse_args(argv)

    if args.command is None:
        parser.print_help()
        return 1

    if args.command == "lsp":
        from ..lsp.server import main as lsp_main
        return lsp_main(["--version"] if args.version else [])

    if args.command == "init":
        try:
            name, created, skipped = init_project(args.directory, library=args.lib)
        except MahProjectError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        print(f"Created Mah project '{name}' in {args.directory}")
        for rel in created:
            print(f"  {rel}")
        if skipped:
            print(f"skipped (already exist): {', '.join(skipped)}")
        cd_prefix = "" if args.directory == "." else f"cd {shlex.quote(args.directory)} && "
        command = "mah test" if args.lib else "mah run"
        print(f"Next: {cd_prefix}{command}")
        return 0

    if args.command == "runc" and args.vm == "llvm":
        try:
            return llvm_vm.run_file(args.file, program_args)
        except llvm_vm.LlvmVmNotFound as e:
            print(e, file=sys.stderr)
            return 2

    if args.command == "runc" and args.vm == "rust":
        try:
            return rust_vm.run_file(args.file, program_args)
        except rust_vm.RustVmNotFound as e:
            print(e, file=sys.stderr)
            return 2

    if args.command == "runc":
        data = read_file_bytes(args.file)
        try:
            run_bytes(data, program_args)
        except ProgramExit as e:
            return e.code
        except MahcFormatError as e:
            print(f"error: invalid .mahc file: {e}", file=sys.stderr)
            return 2
        except MahRuntimeError as e:
            _report_runtime_error(e)
            return 1
        return 0

    if args.command == "install":
        from ..project.install import find_project_root, install

        if args.frozen and args.update is not None:
            print("error: --frozen and --update can't be used together", file=sys.stderr)
            return 2
        install_project, err = find_project_root(args.directory, sys.stderr)
        if err is not None:
            return err
        return install(install_project.root, frozen=args.frozen, update=args.update)

    if args.command == "test":
        from .test_runner import run as run_tests
        return run_tests(args.filter, args.file, args.vm, args.timeout)

    if args.command == "format":
        from ..format.cli import run_format
        return run_format(args.paths, args.check)

    if args.command == "dis":
        data = read_file_bytes(args.file)
        try:
            info, _mahc = bundle.split(data)
            program = decode(data)
        except MahcFormatError as e:
            print(f"error: invalid .mahc file: {e}", file=sys.stderr)
            return 2
        header, _nl, rest = disassemble(program).partition("\n")
        text = f"{header}\n{_runtime_line(info)}\n{rest}"
        if args.out is None:
            print(text, end="")
        else:
            with open(args.out, "w") as f:
                f.write(text)
        return 0

    # M15: `run`/`build` are project-aware -- a missing or directory FILE
    # means "operate on the project found by (a directory-scoped or
    # upward-searching) manifest lookup" instead of a single .mh file.
    # `project` stays `None` for ordinary single-file mode; `targets` is
    # only ever set for a project `build` (the list of `[[target]]`
    # entries to actually write, already resolved from `--target`).
    project = None
    targets = None
    # Self-contained builds resolve and package their selected runtime
    # before compiling anything, so missing runtimes fail early.
    runtimes = {}
    bundle_override = None
    # `mah check`'s exit status (0 unless the level isn't "loose" and
    # something was reported -- see the "check" branch in the try block
    # below); every other command still exits via its own explicit
    # `return`, so this default is never seen by them.
    exit_code = 0
    # M22: only set for `check` -- the level `--level` overrides, else the
    # project's `[types] check`, else (single-file mode) whatever
    # `check_level_for` finds by searching upward from the file itself.
    check_level = None

    if args.command == "run":
        if args.file is None or os.path.isdir(args.file):
            project, err = _resolve_project(args.file)
            if err is not None:
                return err
            args.file = project.entry
        if args.vm is None:
            args.vm = project.run_vm if project is not None else "python"

    elif args.command == "check":
        if args.file is None or os.path.isdir(args.file):
            project, err = _resolve_project(args.file)
            if err is not None:
                return err
            args.file = project.entry
        if args.level is not None:
            check_level = args.level
        elif project is not None:
            check_level = project.type_check
        else:
            check_level = check_level_for(args.file)

    elif args.command == "build":
        if args.file is None or os.path.isdir(args.file):
            if args.out is not None:
                print(
                    "error: --out can't be used when building a project; "
                    "set 'out' in its [[target]] entries",
                    file=sys.stderr,
                )
                return 2
            project, err = _resolve_project(args.file)
            if err is not None:
                return err
            args.file = project.entry
            if not project.targets:
                print(f"error: {project.manifest_path} has no [[target]] entries", file=sys.stderr)
                return 2
            if args.target is None:
                targets = list(project.targets)
            else:
                targets = [t for t in project.targets if t.name == args.target]
                if not targets:
                    available = ", ".join(t.name for t in project.targets)
                    print(
                        f"error: no target named '{args.target}' in {project.manifest_path} "
                        f"(available: {available})",
                        file=sys.stderr,
                    )
                    return 2
        elif args.target is not None and args.target not in ("debug", "release"):
            print(
                "error: --target must be 'debug' or 'release' when building a single file",
                file=sys.stderr,
            )
            return 2

    if args.command == "build":
        if args.self_contained_llvm:
            bundle_override = "llvm"
        elif args.self_contained:
            bundle_override = "rust"
        kinds = {bundle_override} if bundle_override else {t.bundle for t in targets or ()}
        kinds.discard("none")
        if kinds:
            try:
                runtimes = _load_bundle_runtimes(kinds)
            except (llvm_vm.LlvmVmNotFound, rust_vm.RustVmNotFound) as e:
                print(e, file=sys.stderr)
                return 2

    # M22: `run`/`build` pass this to `compile_to_bytes` so a strict/
    # explicit project's type errors become compile errors; single-file
    # mode still honors a manifest found by searching upward from the file
    # (`check_level_for`), so a file inside a project directory isn't
    # accidentally treated as loose.
    if args.command in ("run", "build"):
        check_level = project.type_check if project is not None else check_level_for(args.file)

    entry_str = read_file(args.file)
    pp = preprocess(args.file, entry_str)

    if pp.errors:
        message, offset, _length = pp.errors[0]
        line_info = find_error_line(entry_str, offset)
        if line_info:
            line, row = line_info
            message = f"{message} at position #{line}:{row}"
        raise SyntaxError(message)

    # Runtime errors (`MahRuntimeError`) are already located by the VM
    # itself (a `#L:C`/`file#L:C` suffix baked into the message at raise
    # time -- see code_interpreter.py's `step_task`) -- unlike compile-time
    # errors (`SyntaxError`, still using the old raw-combined-offset
    # convention resolved here), they must NOT be re-mapped: `main()`'s
    # position-substitution regex below only ever matches a bare run of
    # digits (`at position 123`), which a `#L:C` label never is, so it's a
    # no-op on an already-located runtime error message -- this comment
    # exists so that stays true on purpose, not by accident.
    try:
        if args.command == "build" and project is not None:
            # Compile the entry once per distinct profile among the
            # targets being built (usually just "debug" and/or "release"),
            # then reuse each compiled result for every target that shares
            # that profile.
            compiled_by_profile = {}
            for t in targets:
                if t.profile not in compiled_by_profile:
                    compiled_by_profile[t.profile] = compile_to_bytes(
                        preprocessed=pp, target=t.profile, check=check_level,
                        optimize=not args.no_optimize, optimize_ssa=not args.no_ssa,
                    )
            for t in targets:
                os.makedirs(os.path.dirname(t.out), exist_ok=True)
                bundle_kind = bundle_override or t.bundle
                _write_mahc(t.out, compiled_by_profile[t.profile], runtimes.get(bundle_kind))
                rel_out = os.path.relpath(t.out, os.getcwd())
                kind = t.profile
                if bundle_kind != "none":
                    kind += ", self-contained LLVM" if bundle_kind == "llvm" else ", self-contained"
                print(f"built {t.name} ({kind}) -> {rel_out}")
        elif args.command == "build":
            build_target = args.target if args.target is not None else "debug"
            data = compile_to_bytes(
                preprocessed=pp, target=build_target, check=check_level,
                optimize=not args.no_optimize, optimize_ssa=not args.no_ssa,
            )
            out_path = args.out if args.out is not None else _default_mahc_path(args.file)
            _write_mahc(out_path, data, runtimes.get(bundle_override))
        elif args.command == "run":
            data = compile_to_bytes(preprocessed=pp, target="debug", check=check_level)
            if args.vm == "rust":
                try:
                    return rust_vm.run_bytes(data, program_args)
                except rust_vm.RustVmNotFound as e:
                    print(e, file=sys.stderr)
                    return 2
            if args.vm == "llvm":
                try:
                    return llvm_vm.run_bytes(data, program_args)
                except llvm_vm.LlvmVmNotFound as e:
                    print(e, file=sys.stderr)
                    return 2
            try:
                run_bytes(data, program_args)
            except ProgramExit as e:
                return e.code
        elif args.command == "check":
            _, diagnostics = run_type_check(preprocessed=pp)
            reportable = typecheck.reportable(diagnostics, check_level)
            counts = {"error": 0, "warning": 0}
            for diag in reportable:
                severity = "warning" if typecheck.is_warning(diag, check_level) else "error"
                counts[severity] += 1
                print(f"{severity}: {format_diagnostic(pp, diag)}")
            if not reportable:
                print("no type errors")
            else:
                print(
                    ", ".join(
                        f"{count} {severity if count == 1 else severity + 's'}"
                        for severity, count in counts.items()
                        if count
                    )
                )
            if counts["error"]:
                exit_code = 1
    except (rust_vm.RustVmNotFound, llvm_vm.LlvmVmNotFound) as e:
        print(e, file=sys.stderr)
        return 2
    except MahRuntimeError as e:
        _report_runtime_error(e)
        return 1
    except Exception as e:
        (message, *_) = e.args
        message = demangle_message(message)
        pos = re.findall(r"at position '?(\d+)'?", message)
        if not len(pos):
            e.args = (message,)
            raise e
        [pos] = pos
        label = _location_label(pp, pp.entry_path, int(pos))
        if not label:
            e.args = (message,)
            raise e
        message = message.replace(pos, label)
        e.args = (message,)
        raise e

    return exit_code


def _load_bundle_runtimes(kinds: set[str]) -> dict[str, tuple]:
    """Load each requested payload once across all selected build targets."""
    rust_path = rust_vm.find_vm()
    rust_version, rust_target = rust_vm.vm_version(rust_path)
    rust_minor = rust_vm.vm_bytecode_minor(rust_path)
    runtimes = {}
    if "rust" in kinds:
        with open(rust_path, "rb") as f:
            runtimes["rust"] = ("rust", f.read(), rust_version, rust_target, rust_path, rust_minor)
    if "llvm" in kinds:
        llvm_path = llvm_vm.find_vm()
        llvm_version, llvm_target = llvm_vm.vm_info(llvm_path)
        if rust_target != llvm_target:
            raise llvm_vm.LlvmVmNotFound(
                f"error: LLVM runtime targets {llvm_target}, but its fallback targets {rust_target}"
            )
        runner = llvm_vm.find_aot_runner()
        runtimes["llvm"] = ("llvm", (llvm_path, runner), llvm_version, llvm_target, rust_path, rust_minor)
    return runtimes


def _write_mahc(path: str, data: bytes, runtime: tuple | None = None) -> None:
    """Write a built program as a directly executable file, with the
    execute bits added wherever the read bits are set: SHEBANG then the
    bytecode (so `./prog.mahc` runs it via `mah runc`), or -- with
    `runtime` = (kind, payload, version, target, path, max-minor) for a
    self-contained bundle. The bytecode version must be supported by the
    embedded Rust VM, which also serves as the fallback for LLVM bundles."""
    if runtime is not None:
        kind, payload, version, target, rust_path, max_minor = runtime
        rust_vm.check_supports(rust_path, max_minor, decode(data).minor)
        if kind == "llvm":
            compiler, runner = payload
            payload = llvm_vm.bundle_payload(compiler, rust_path, runner, data)
        data = bundle.build(payload, version, target, data, kind)
    with open(path, "wb") as f:
        if runtime is None:
            f.write(SHEBANG)
        f.write(data)
    mode = os.stat(path).st_mode
    os.chmod(path, mode | ((mode & 0o444) >> 2))


def _runtime_line(info) -> str:
    """`mah dis`'s second line: which runtime, if any, the file carries."""
    if info is None:
        return "runtime: none (plain bytecode, runs on an installed mah)"
    name = "mah-llvm" if info.runtime_kind == "llvm" else "mah-vm"
    return f"runtime: {info.runtime_kind} {name} {info.vm_version} ({info.vm_target}), self-contained, {info.vm_size} bytes"


def _report_runtime_error(e: MahRuntimeError) -> None:
    """M14: a runtime error ends the program (Mah has no catchable errors
    yet -- see docs/MAHC_FORMAT.md §6.8). Print it as `RuntimeError: ...`
    on stderr rather than letting Python print the exception class's full
    module path (`mah.runtime_values.MahRuntimeError: ...`)."""
    print(f"RuntimeError: {e}", file=sys.stderr)


def read_file_bytes(file_name: str) -> bytes:
    try:
        with open(file_name, "rb") as f:
            return f.read()
    except FileNotFoundError:
        print(f"Error: file not found '{file_name}'", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    raise SystemExit(main())
