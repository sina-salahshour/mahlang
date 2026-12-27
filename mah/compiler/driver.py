"""The compiler driver: source text/file -> `mah.bytecode.program.Program`
(or straight to encoded bytes) -- preprocess -> lex -> parse -> resolve ->
codegen -> lower, in one place, so `mah run`/`mah build` and
`tests/support.py` share exactly one front-end pipeline instead of each
re-implementing it (M14_SPEC.md #4).

Compile-time errors are raised the same way they always were: a
`SyntaxError` whose message already has its position resolved to a
`#line:col`/`file#line:col` label (`mah/cli/main.py`'s existing
`generate_code` used the same convention; kept here so both share it).
"""

from __future__ import annotations

import os
import re

from ..bytecode.encode import encode
from ..bytecode.lower import line_col, lower
from ..bytecode.program import Program
from ..preprocessor import Preprocessed, demangle_message, preprocess, source_label
from ..project.package_paths import package_of_path
from . import typecheck
from .codegen import Codegen
from .lexer import Lexer
from .parser import Parser
from . import ast_nodes as ast
from .ast_nodes import EnumDecl, ImplDecl, LetStmt, StructDecl, TestDecl, TraitDecl
from .resolve import Resolver


def _location_label(pp, entry_path: str, combined_offset: int) -> str | None:
    path, src_offset = pp.map_to_source(combined_offset)
    text = pp.files.get(path, "")
    if src_offset > len(text):
        return None
    line, col = line_col(text, src_offset)
    if path == entry_path:
        return f"#{line}:{col}"
    return f"{source_label(path)}#{line}:{col}"


def _format_located_messages(pp, items: list[tuple[str, int]], prefix: str = "") -> str:
    """Shared by `_format_parser_errors` and the type-checker's diagnostic
    formatting: demangle each message, resolve its position to a
    `#line:col`/`file#line:col` label, and join one per line. `items` is a
    list of `(message, position)` pairs; `position` is only used as a
    fallback when `message` doesn't itself cite a position (see the
    `cited` comment below)."""
    lines = []
    for message, position in items:
        message = demangle_message(message)
        # Map the position the message itself cites, which isn't always the
        # token the parser recorded (e.g. a range error cites its `..`
        # operator, a duplicate-keyword error the keyword's name); fall back
        # to the recorded position.
        cited = re.search(r"at position '?(\d+)'?", message)
        label = _location_label(pp, pp.entry_path, int(cited.group(1)) if cited else position)
        if label:
            if cited:
                message = message[: cited.start()] + f"at position {label}" + message[cited.end():]
            else:
                message = f"{message} at position {label}"
        lines.append(f"{prefix}{message}")
    return "\n".join(lines)


def _format_parser_errors(pp, errors: list) -> str:
    lines = []
    for diagnostic in errors:
        message, position = diagnostic.message, diagnostic.position
        if diagnostic.length is None:
            lines.append(_format_located_messages(pp, [(message, position)]))
        else:
            label = _location_label(pp, pp.entry_path, position)
            lines.append(f"{message} at position {label}" if label else message)
    return "\n".join(lines)


class ParseError(SyntaxError):
    """Source diagnostics rendered with file and line information."""

    def __init__(self, pp, diagnostics):
        self.diagnostics = tuple(diagnostics)
        super().__init__(_format_parser_errors(pp, self.diagnostics))


def _format_type_diagnostics(pp, diagnostics: list) -> str:
    """One `type error: ...` line per diagnostic, located and demangled
    exactly like `_format_parser_errors` (same helper, so the two can't
    drift), for the `SyntaxError` `compile_to_program` raises in
    strict/explicit mode."""
    return _format_located_messages(pp, [(d.text(), d.position) for d in diagnostics], prefix="type error: ")


def format_diagnostic(pp, diag) -> str:
    """The located, demangled form of one `TypeDiagnostic`, with no
    `type error: ` prefix -- for `mah check`, which prints its own
    `warning: `/`error: ` prefix per diagnostic."""
    return _format_located_messages(pp, [(diag.text(), diag.position)])


def drop_package_diagnostics(pp, diagnostics: list) -> list:
    """M43 (docs/PACKAGES.md): type diagnostics located in an installed
    package's files are dropped, so a strict project can use a package
    written loosely (the package's own `mah check` is for its author)."""
    kept = []
    for d in diagnostics:
        position = getattr(d, "position", None)
        if position is not None and package_of_path(pp.map_to_source(position)[0]) is not None:
            continue
        kept.append(d)
    return kept


TEST_SUFFIX = ".test.mh"

# M28 (docs/MAH_TEST.md): what a test file's own top level may hold -- no
# statement that would run by itself.
_TEST_FILE_DECLARATIONS = (LetStmt, StructDecl, EnumDecl, TraitDecl, ImplDecl, TestDecl)


def is_test_file(path: str | None) -> bool:
    return path is not None and path.endswith(TEST_SUFFIX)


def _check_test_file(pp, program: list) -> None:
    """M28: in a test file, only declarations and `test` blocks at the top
    level (imports are already gone), and `test` blocks only in the test
    file itself, not in something it imports."""
    for stmt in program:
        position = getattr(stmt, "position", None)
        in_entry = position is not None and pp.map_to_source(position)[0] == pp.entry_path
        if isinstance(stmt, TestDecl) and not in_entry:
            raise SyntaxError(
                _format_located_messages(pp, [("'test' blocks are only allowed in the test file itself", position)])
            )
        if in_entry and not isinstance(stmt, _TEST_FILE_DECLARATIONS):
            raise SyntaxError(
                _format_located_messages(
                    pp,
                    [
                        (
                            "A test file may only contain declarations and 'test' blocks; "
                            "move this statement into a test",
                            position,
                        )
                    ],
                )
            )


def _module_initializer(pp: Preprocessed, module, statements: list) -> list:
    """Lower a deferred module to a guarded, once-only initializer closure.

    Keep bindings in the program frame, so functions returned by the module
    and later imports continue to refer to the same slots.
    """
    pos = module.start
    name = f"__mah_init_{pp.module_index[module.path]}"
    declarations = []
    body = []
    for site in module.imports:
        if not site.scoped and site.resolved in pp.deferred_modules:
            target = f"__mah_init_{pp.module_index[site.resolved]}"
            body.append(ast.ExprStmt(ast.Call(ast.Ident(target, site.position), [], site.position), site.position))
    for stmt in statements:
        if isinstance(stmt, (StructDecl, EnumDecl, ImplDecl, TraitDecl)) or (
            isinstance(stmt, LetStmt) and stmt.is_decl
        ):
            declarations.append(stmt)
        elif isinstance(stmt, LetStmt):
            # Allocate the global binding now; its initializer runs at import.
            declarations.append(LetStmt(
                stmt.name, ast.EnumLit("Option", "none", [], stmt.position), stmt.position,
                name_position=stmt.name_position, type_ann=stmt.type_ann, deferred=True,
            ))
            body.append(ast.AssignStmt(ast.Ident(stmt.name, stmt.name_position), stmt.value, stmt.position))
        else:
            body.append(stmt)
    # The synthetic declaration has no source identifier. Keep it distinct
    # from the user's first declaration in the resolver's position index.
    init = ast.FnExpr(name, [], ast.Block(body, pos), pos, module_initializer=True)
    declarations.append(LetStmt(name, init, pos, name_position=-1 - pp.module_index[module.path], is_decl=True))
    return declarations


def parse_modules(pp: Preprocessed, *, test: bool = False) -> tuple[list, list]:
    """Parse each module at its own EOF, retaining recoverable editor diagnostics."""
    program = []
    diagnostics = []
    scoped_targets = {site.resolved for module in pp.modules.values() for site in module.imports if site.scoped}
    for path in pp.modules:
        if path in scoped_targets and path not in pp.deferred_modules:
            # A static import already initializes this module.
            pos = pp.modules[path].start
            name = f"__mah_init_{pp.module_index[path]}"
            program.append(LetStmt(name, ast.FnExpr(name, [], ast.Block([], pos), pos), pos,
                                   name_position=-1 - pp.module_index[path], is_decl=True))
    for module in pp.modules.values():
        lexer = Lexer(module.text, offset=module.start)
        parser = Parser(lexer, allow_tests=test and module.path == pp.entry_path)
        statements = parser.parse_program()
        if module.path in pp.deferred_modules:
            statements = _module_initializer(pp, module, statements)
        program.extend(statements)
        diagnostics.extend(parser.diagnostics)
    return program, diagnostics


def _parse_and_resolve(
    *, path: str | None, text: str | None, test: bool = False, preprocessed: Preprocessed | None = None
):
    """preprocess -> lex -> parse -> resolve, shared by `compile_to_program`
    and `type_check` so the two front ends can't drift. Raises `SyntaxError`
    for a preprocess or parse error (already located); a resolve error
    propagates as whatever `Resolver.resolve_program` raises, unformatted
    (the caller is expected to locate it the same way every other compile-
    time error is, via `_location_label`)."""
    if preprocessed is None:
        if path is not None and text is None:
            with open(path, encoding="utf-8") as handle:
                text = handle.read()
        pp = preprocess(path, text)
    else:
        pp = preprocessed
    if pp.errors:
        message, offset, _length = pp.errors[0]
        entry_text = pp.files.get(pp.entry_path, text or "")
        line, col = line_col(entry_text, offset)
        raise SyntaxError(f"{message} at position #{line}:{col}")

    program, diagnostics = parse_modules(pp, test=test)
    if diagnostics:
        raise ParseError(pp, diagnostics)
    if test:
        _check_test_file(pp, program)

    resolver = Resolver(prelude_start=pp.prelude_start, pp=pp)
    resolver.resolve_program(program)

    return pp, program, resolver


def compile_to_program(
    *,
    path: str | None = None,
    text: str | None = None,
    target: str = "debug",
    check: str = "loose",
    strict_nullability: bool = False,
    test: bool = False,
    preprocessed: Preprocessed | None = None,
    optimize: bool = True,
    optimize_ssa: bool = True,
) -> Program:
    """`test=True` (M28, `mah test`) compiles a test file: its `test`
    blocks, and a TESTS table in the output. Otherwise a `.test.mh` file is
    refused -- tests never end up in `mah run`/`mah build` output.

    A `preprocessed` result supplies the entry path, source and mapping.
    `optimize` controls the IR pipeline independently of the debug target.
    `optimize_ssa=False` retains the control-flow optimizations alone."""
    if preprocessed is not None:
        path = preprocessed.entry_path
    if not test and is_test_file(path):
        raise SyntaxError(f"'{os.path.basename(path)}' is a test file; run it with `mah test`")
    pp, program, resolver = _parse_and_resolve(path=path, text=text, test=test, preprocessed=preprocessed)

    # M22: zero cost under "loose" -- the checker never runs at all.
    if check != "loose":
        diagnostics = drop_package_diagnostics(
            pp, typecheck.check_program(
                program, resolver, strict_nullability=strict_nullability, report_unsupported=check == "explicit",
            ),
        )
        # M26: a warning-only diagnostic (a `catch` arm for an error that's
        # never thrown) never fails a build.
        reportable = [d for d in typecheck.reportable(diagnostics, check) if not typecheck.is_warning(d, check)]
        if reportable:
            raise SyntaxError(_format_type_diagnostics(pp, reportable))

    codegen = Codegen(resolver.global_frame, pp)
    buf = codegen.generate(program)

    return lower(buf, resolver, pp, target=target, optimize=optimize, optimize_ssa=optimize_ssa)


def compile_to_bytes(
    *,
    path: str | None = None,
    text: str | None = None,
    target: str = "debug",
    check: str = "loose",
    strict_nullability: bool = False,
    test: bool = False,
    preprocessed: Preprocessed | None = None,
    optimize: bool = True,
    optimize_ssa: bool = True,
) -> bytes:
    return encode(compile_to_program(
        path=path, text=text, target=target, check=check, test=test, preprocessed=preprocessed,
        strict_nullability=strict_nullability,
        optimize=optimize, optimize_ssa=optimize_ssa,
    ))


def type_check(
    *, path: str | None = None, text: str | None = None, preprocessed: Preprocessed | None = None,
    strict_nullability: bool = False, report_unsupported: bool = False,
):
    """preprocess -> lex -> parse -> resolve -> the full, unfiltered
    checker output, for `mah check` (which filters/labels the result
    itself with `typecheck.reportable`/`format_diagnostic`). Unlike
    `compile_to_program`, this never raises for a type diagnostic -- only
    for a preprocess/parse error (`SyntaxError`, exactly as
    `compile_to_program` raises it) or a resolve error (propagated
    unchanged, exactly as `compile_to_program` lets it propagate).

    Returns `(pp, diagnostics)`: `pp` (the `Preprocessed` result) is
    needed by the caller to locate each diagnostic (`format_diagnostic`)."""
    if preprocessed is not None:
        path = preprocessed.entry_path
    pp, program, resolver = _parse_and_resolve(path=path, text=text, test=is_test_file(path), preprocessed=preprocessed)
    diagnostics = drop_package_diagnostics(
        pp, typecheck.check_program(
            program, resolver, strict_nullability=strict_nullability, report_unsupported=report_unsupported,
        ),
    )
    return pp, diagnostics
