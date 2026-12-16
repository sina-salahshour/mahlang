"""Codegen pass: walks the *resolved* AST and emits 3-address IR tuples
`(op, arg1, arg2, dest)` that code_interpreter.py runs (see
docs/_archive/RUNTIME.md and docs/_archive/V2_DESIGN.md's M1 milestone).

M1 IR shape: every operand that used to be a bare integer address is now
a `(depth, slot)` tuple -- read at runtime by starting at the currently
executing `Frame` and walking `.static_parent` `depth` times, then
indexing `.slots[slot]` (see runtime_values.py / code_interpreter.py's
`_read`/`_write`). Codegen never inspects `depth`/`slot` itself; it just
carries whatever the resolver (or `_temp()`, always `(0, slot)`) produced.

New/changed opcodes for the heap-frame calling convention:
- `closure`: `arg1` = code address to jump to, `arg2` = `(slot_count,
  param_count, name)` metadata, `dest` = where to store the freshly
  created `Closure` value (capturing the *current* frame as its
  `defining_frame`).
- `call`: `arg1` = address of the `Closure` value to invoke, `arg2` = a
  tuple of argument addresses, `dest` unused (`None`) -- the callee's
  frame is built at runtime from `Closure.slot_count`/`param_count`, and
  arity is checked there too, since the callee is not always statically
  known (it may be a closure value passed around at runtime).
- `ret`: `arg1` = address of the return value, which is copied into an
  interpreter-local "return register" (not a `Frame` slot -- mirrors a
  hardware calling convention's return register); `arg2`/`dest` unused.
- `retval`: (new) no operands but `dest` -- copies the return register
  into `dest`, which is only valid to run immediately after a `call`
  returns, once the caller's frame is current again (this two-instruction
  `call`/`retval` split exists because the destination-in-caller can't be
  known until after the call returns).

If/while backpatching is unchanged from M0: emit a placeholder, remember
its address, patch it once the jump target is known.

New opcodes for M2 (`struct`, see docs/_archive/V2_DESIGN.md's M2 milestone):
- `struct`: `arg1` = type name (string), `arg2` = tuple of `(field_name,
  value_addr)` pairs, `dest` = where to store the newly constructed
  `StructInstance`.
- `getfield`: `arg1` = address of the struct value, `arg2` = field name
  (string), `dest` = where to store the read value.
- `setfield`: `arg1` = address of the struct value, `arg2` = field name
  (string), and the 4th slot -- named `dest` for every other opcode -- is
  repurposed here to hold the address of the value being *stored*, not a
  destination: there is no actual destination, since the mutation happens
  in place on the heap object itself. Call this out so it doesn't read as
  a mistake later: `setfield`'s 4-tuple has two "source" operands and zero
  "dest" operands.
`StructDecl` emits no instructions at all -- it's purely a compile-time
declaration consumed by resolve.py's `struct_decls` registry.

New opcode for M3 (`enum`, see docs/_archive/V2_DESIGN.md's M3 milestone):
- `enum`: `arg1` = enum type name (string), `arg2` = `(variant_name,
  field_pairs)` where `field_pairs` is a tuple of `(field_name, value_addr)`
  pairs (empty tuple for a unit variant), `dest` = where to store the newly
  constructed `EnumInstance`. `EnumDecl` emits no instructions, exactly
  like `StructDecl` -- purely a compile-time declaration consumed by
  resolve.py's `enum_decls` registry.
`FieldAccess` codegen checks the resolver-set `expr.enum_unit_type` first:
when set, `expr.obj` was never actually resolved as a variable (its
`.address` is `None`, since the resolver determined this node is really a
bare `Type.Variant` unit-variant construction, not field access -- see
resolve.py's module docstring), so `gen_expr(expr.obj)` must NOT be called;
instead this emits the `enum` opcode directly with zero fields. The
built-in `none` literal is special-cased further still, to keep it a true
reused singleton rather than a freshly allocated (if value-equal) object
per use: `EnumLit(type_name="Option", variant="none")` emits a plain `ld`
of the shared `runtime_values.NONE_VALUE` object instead of the generic
`enum` construction instruction.

New opcodes for M4 (`match`, see docs/_archive/V2_DESIGN.md's M4 milestone):
- `matchtag`: `arg1` = address of the value being tested, `arg2` =
  `(kind, type_name, variant_or_none)` where `kind` is `"struct"` or
  `"enum"` (`variant_or_none` is `None` for a struct pattern), `dest` =
  boolean result (matched or not).
- `matchfail`: `arg1` = `None`, `arg2` = `None`, and the 4th slot -- `dest`
  for every other opcode -- is repurposed to hold the source position (for
  the error message), mirroring `setfield`'s precedent of repurposing that
  slot when there's no real destination: `matchfail` never writes anywhere,
  it always raises.
`_gen_match`/`_gen_pattern_check` compile each arm's pattern into a chain
of checks that all thread into one shared `failure_jumps` list per arm
(collected across arbitrarily nested sub-patterns, via one `failure_jumps`
list passed down the recursion) -- once every check in that arm's pattern
has been emitted and the arm's body compiled, every one of that arm's
placeholders gets patched to jump to the next arm's first instruction. This
gives correct short-circuit AND semantics (an earlier failing check skips
straight to the next arm, never reaching later checks in the same pattern
or the body) at arbitrary nesting depth, using the exact same
emit-placeholder-then-backpatch primitive `_gen_if`/`_gen_while` already
use -- no new control-flow mechanism. If no arm's pattern matches, control
falls through to a `matchfail` instruction emitted once at the end of the
whole `match` (M4 has no exhaustiveness checking -- see docs/_archive/NEXT_PHASES.md
-- so this is a genuine runtime possibility, not just a safety net).

M5 (see docs/_archive/V2_DESIGN.md's M5 milestone) unifies `_gen_if`/`_gen_match`
into destination-threading `_gen_if_into`/`_gen_match_into`: every branch/
arm body writes its value into a caller-supplied `dest` address via the new
`_gen_block_into` (a block's tail value, or `none` if it has none) instead
of only running for side effects. `gen_stmt`'s `IfStmt`/`MatchStmt` cases
are now thin callers of these, passing a throwaway `self._temp()` as
`dest`; `gen_expr` gains matching `IfStmt`/`MatchStmt`/`Block` cases that
do the same but return the `dest` address, so `if`/`match`/bare blocks work
as expressions (let value, call argument, function tail, ...) via the
exact same codegen, with no special-casing of nesting depth -- an `if`
inside a `match` arm's tail, a block inside an `if` branch, etc., all fall
out for free from `gen_expr`/`_gen_block_into`/`_gen_if_into`/
`_gen_match_into` recursively calling back into each other as needed.
`_gen_fn_expr`'s implicit-return trailer changes from unconditionally
loading `NONE_VALUE` to using `gen_block`'s returned tail address when
there is one -- generalizing "a function that falls off the end always
returns `none`" (M1) to "a function that falls off the end returns its
body block's tail value, which is `none` if there is none," a strict
superset since M0-M4 never had syntax that could produce a non-`None`
tail (see this milestone's writeup for why that's safe). `BlockStmt`'s old
`gen_stmt` case is retired -- a bare block used as a statement is now
`ExprStmt(value=Block(...))`, compiled via the ordinary `ExprStmt`
dispatch (`gen_expr` on a `Block` with a throwaway temp, discarded).

M12 (see docs/_archive/V2_DESIGN.md's M12 milestone) removes the fixed 400-
instruction cap -- `CodeBuffer.code` is now a plain growing list instead of
a pre-allocated `[None] * 1000` array (`CODE_LIMIT` was 400 before M12; it's
now a 1,000,000-instruction sanity ceiling, not a real program size limit).
New opcodes for traits/impl/method calls:
- `defmethod`: `arg1` = address of the Closure, `arg2` = `(type_name,
  trait_name_or_None, method_name, is_method)`, `dest` = None. Registers
  one entry in code_interpreter.py's runtime `method_table` -- emitted once
  per `ImplDecl.registrations` entry, at program start (before the first
  ordinary top-level statement runs), so every method is available for
  dispatch regardless of where in the file it's textually declared.
- `callmethod`: `arg1` = receiver address, `arg2` = `(method_name,
  arg_addrs_tuple_excluding_receiver, trait_name_or_None,
  source_position)`, `dest` = None; ALWAYS immediately followed by a
  `retval` (same call/retval split as `call` -- the callee's frame is only
  known/switched at runtime, so the destination-in-caller write can't
  happen until control returns).
`MethodCall` codegen picks one of three shapes depending on what the
resolver set on the node (see `ast_nodes.py`'s `MethodCall` docstring):
`static_address` set compiles to an ordinary `call`/`retval` pair (no
`callmethod` at all -- the resolver already pinned down exactly which
Closure this is, at compile time, so there's nothing left to dispatch on
at runtime); `trait_name` set or neither set both compile to
`callmethod`/`retval`, differing only in whether `trait_name` narrows
dispatch to one specific trait or leaves it to the interpreter's normal
inherent-then-single-trait-else-ambiguous lookup. `TraitDecl`/`ImplDecl`
themselves emit no instructions in `gen_stmt` (like `StructDecl`/
`EnumDecl`) -- all of their runtime effect is the `generate`-time
`defmethod` hoisting described above.

M13 extends `detach` to accept a `MethodCall` operand (`detach
obj.method(args)`, `detach Type.method(args)`, `detach Trait.method(recv,
...)`), not just a plain `Call` -- see the parser's `_parse_detach`.
New opcode: `detachmethod` -- same operand shape as `callmethod` (`arg1` =
receiver address, `arg2` = `(method_name, arg_addrs_tuple_excluding_
receiver, trait_name_or_None, source_position)`), but `dest` receives a
(possibly still-pending) `Promise`, mirroring `detach`, and there is no
following `retval` (unlike `callmethod`, which is always paired with one).
`DetachExpr` codegen picks between three shapes for a `MethodCall` operand,
mirroring `_gen_method_call`: `static_address` set -> an ordinary `detach`
(the callee address is just the hidden global slot, exactly like a plain
`detach some_fn(...)`); `trait_name` set or neither set -> `detachmethod`,
the receiver being `args[0]` for the former and `obj` for the latter.

M41a (docs/REFLECTION.md, docs/MAHC_FORMAT.md 1.14) adds three IR ops and one
helper:
- `loadtype`: `arg1` = `("struct" | "enum" | "prim", name)` (set by the
  resolver on an `Ident`), `dest` = where the `Type` value goes.
- `callspread` / `callmethodspread`: like `call`/`callmethod` (`callee`/`recv`
  first, and `(method_name, ..., trait, source_position)` in `arg2` for the
  latter), but the argument operands are one Vector address and one Map
  address, built by `_gen_spread_args` for a call that has `...`/`**`
  arguments. Both are followed by `retval`.
- `spread`: `arg1` = the Vector (or Map) being built, `arg2` = the Vector
  (Map) to append (merge) into it, `dest` = the keyword flag (again a
  repurposed slot, like `setfield`'s).
The closure IR op's metadata also carries `(FnExpr, type parameters in scope)`
for `lower.py`'s META section, and `CodeBuffer.struct_asts`/`enum_asts` the
type declarations.

New opcodes for M9 (`defer`, see docs/_archive/V2_DESIGN.md's M9 milestone): a
`DeferStmt` is compiled as the body of a synthesized zero-arg `FnExpr`
(parser-built), so `defer <stmt>` codegen is just `gen_expr` on that
closure followed by `deferadd` (push it onto the current runtime defer
scope). `gen_block` conditionally emits `deferpush`/drains-and-pops a
defer scope around a block's normal statement/tail codegen -- but ONLY
when that block directly contains at least one `DeferStmt` in
`block.stmts` (not nested inside a sub-block), so a block with no direct
defer costs zero extra instructions (important: `CODE_LIMIT` is 400 and
no pre-M9 example uses `defer`). `_emit_drain_one_defer_scope` emits a
small runtime loop around three new opcodes -- `deferpeek` (any pending
closures left?), `deferpopclosure` (pop the most-recently-pushed one),
`deferscopepop` (discard the now-empty scope) -- and invokes each popped
closure through the ordinary `call`/`retval` opcodes, discarding its
return value, so no new call mechanism is needed. A compile-time counter,
`self._defer_depth`, tracks how many defer-scopes are open relative to
the start of the current function's (or top-level program's) own body;
`return`/`break`/`continue` call `_emit_defer_unwind` to drain exactly
the right number of scopes (all of them for `return`; only the ones
opened since loop entry for `break`/`continue`, via each loop context's
saved `defer_depth_at_entry`) before actually jumping, since either can
jump out of multiple nested blocks at once. `_gen_fn_expr` saves/resets/
restores `_defer_depth` around a function's own body, parallel to
`frame_stack`/`_fn_depth`, so a nested function's `return` never unwinds
an enclosing function's or loop's scopes. `generate` (the top-level
entry point) applies the same conditional push/drain to the top-level
statement list, so a top-level `defer` runs at program end.
"""

from __future__ import annotations

import dataclasses
from decimal import Decimal

from .ast_nodes import (
    AtomicExpr,
    RetryExpr,
    TestDecl,
    NativeCall,
    AssignStmt,
    Binary,
    BindPat,
    Block,
    BoolLit,
    BreakStmt,
    Call,
    ContinueStmt,
    CosExpr,
    DeferStmt,
    DetachExpr,
    EnumDecl,
    EnumLit,
    EnumPat,
    ErrorNode,
    ExprStmt,
    ForStmt,
    Index,
    MapLit,
    VectorLit,
    FieldAccess,
    FnExpr,
    Ident,
    IfStmt,
    ImplDecl,
    LetStmt,
    MatchStmt,
    MethodCall,
    NumberLit,
    PrintStmt,
    RangePat,
    ReturnStmt,
    SinExpr,
    SleepAsyncExpr,
    SpreadArg,
    StringLit,
    StructDecl,
    StructLit,
    StructPat,
    ThrowExpr,
    TraitDecl,
    TryExpr,
    TypePat,
    Unary,
    WhileStmt,
    WildcardPat,
)
from ..preprocessor import demangle_message
from ..runtime_values import NONE_VALUE


# A step inside these bounds cannot overflow Mah's Number context.
# Larger ranges keep the prelude's error location and iteration behavior.
_INLINE_RANGE_LIMIT = Decimal("1e18")


def _contains_direct_defer(node) -> bool:
    """M25 (docs/MAHC_FORMAT.md #5.5): whether `node` (a function body's
    `Block`, or the top-level program's `list[Stmt]`) contains a
    `DeferStmt` anywhere in its own code -- any nesting depth of `if`/
    `while`/`for`/`match`/`try`/blocks, but never descending into a
    nested `FnExpr`'s own body (that function's defers are its own
    concern, handled by its own, independent compilation of
    `Codegen._gen_fn_expr`). Generic dataclass-field walk, mirroring
    `compiler/typecheck.py`'s `_walk` but stopping at `FnExpr`."""
    stack = [node]
    while stack:
        n = stack.pop()
        if isinstance(n, (list, tuple)):
            stack.extend(n)
            continue
        if isinstance(n, DeferStmt):
            return True
        if isinstance(n, FnExpr):
            continue
        if dataclasses.is_dataclass(n) and not isinstance(n, type):
            for f in dataclasses.fields(n):
                value = getattr(n, f.name)
                if isinstance(value, (list, tuple)) or dataclasses.is_dataclass(value):
                    stack.append(value)
    return False

# M12: was a hard 400-instruction program-size limit before M12; now just a
# sanity ceiling far beyond any real program, guarding against a genuine
# runaway/bug rather than rejecting ordinary-sized programs -- see this
# module's docstring.
CODE_LIMIT = 1_000_000


class CodeBuffer:
    """Holds the emitted instruction array -- the direct replacement for
    v1's `IRGenerator.sstack`/`write_code`/`get_temp_address`."""

    def __init__(self):
        # M12: a growing list instead of a pre-allocated `[None] * 1000`
        # array -- see this module's docstring and `CODE_LIMIT` above.
        self.code: list = []
        self.code_pointer = 0
        self.global_slot_count = 0
        # M28: `(name, global slot, source position)` per test block.
        self.tests: list = []
        # M14: parallel to `code` -- the source position (a combined-text
        # offset, or None) in effect when each instruction was emitted, for
        # `mah/bytecode/lower.py`'s DEBUG section. Appended on a normal
        # emit; a backpatch-emit (an explicit `address`) overwrites an
        # existing slot's *code*, not its position, which was already
        # correctly recorded when that placeholder was first emitted -- see
        # `Codegen._pos`/`current_pos` below.
        self.positions: list = []
        # A nested function's body is interleaved with its enclosing code.
        # Entry labels identify the owner of each instruction and its first
        # compiler-generated slot (the resolver has allocated all named slots).
        self.owners: list[int] = []
        self.owner = 0
        self.temp_starts: dict[int, int] = {}
        self.parents: dict[int, int] = {}
        # M14: the position `Codegen` wants attributed to the next normal
        # emit -- set by `Codegen.gen_stmt`/`gen_expr`/`_gen_pattern_check`
        # on entry (see those methods), read here on every normal emit.
        self.current_pos = None
        # M25 (docs/MAHC_FORMAT.md #4.8/#5.3): (start, end, handler, slot)
        # tuples, appended in innermost-first order as each `try`/DRAIN/
        # function-defer region closes -- see `Codegen._close_region`/
        # `_emit_handler_entries`. Lowering uses these labels to preserve
        # handler order and relocate each protected region and target.
        self.handlers: list = []
        # M41a (docs/MAHC_FORMAT.md #4.10): the struct/enum declarations
        # codegen met, by name -- `lower.py`'s META section reads their
        # written annotations and doc comments from them.
        self.struct_asts: dict = {}
        self.enum_asts: dict = {}

    def emit(self, code, address: int | None = None) -> int:
        if address is None:
            if self.code_pointer >= CODE_LIMIT:
                raise RuntimeError("CodeBlock is full")
            addr = self.code_pointer
            self.code.append(code)
            self.positions.append(self.current_pos)
            self.owners.append(self.owner)
            self.code_pointer += 1
            return addr
        self.code[address] = code
        return address


class Codegen:
    def __init__(self, global_frame_level, pp=None):
        # M41b: the `Preprocessed` result, when there is one -- the decorator
        # phase (`_decorator_phases`) needs to know which module (source
        # file) a declaration or statement belongs to.
        self._pp = pp
        # M41c: the global addresses of std:reflect's private hook helpers
        # (set by the resolver for a program that has decorators; empty
        # otherwise) -- what the setup calls, `paramhooks` checks, struct
        # literals and field assignments below call. Truthy only when this
        # program has any decorator, which is also when field assignments
        # get their runtime check.
        self._hooks: dict = getattr(global_frame_level, "hook_helpers", None) or {}
        # M41c: the struct types with decorators on themselves or a field
        # (their literals get a `hooks.of` check).
        self._decorated_structs: set = set()
        # M41b: ids of the top-level `fn` declarations whose closures were
        # created up front (only in a program that has decorators).
        self._hoisted_fns: set = set()
        self.buf = CodeBuffer()
        self.frame_stack = [global_frame_level]
        self._while_stack: list[dict] = []
        self._fn_depth = 0
        # M9: how many defer-scopes are currently open, relative to the
        # start of the current function's (or the top-level program's) own
        # body -- see `_emit_defer_unwind`/`gen_block`/`_gen_fn_expr`.
        self._defer_depth = 0
        # The FnExprs currently being compiled, innermost last -- see
        # `_reject_in_detached`.
        self._fn_stack: list = []
        # M25 (docs/MAHC_FORMAT.md #5.3): open regions of the function (or
        # top-level program) currently being compiled -- a stack (regions
        # always close in exactly the reverse order they opened, since
        # every open/close pair is scoped to one Python call's own control
        # flow). Each region is `{"segments": [...], "cur_start": int |
        # None}` -- see `_open_region`/`_close_region`/`_pause_regions`/
        # `_resume_regions`.
        self._open_regions: list = []
        # M14: the source position (a combined-text offset) attributed to
        # whatever gets emitted next -- see `gen_stmt`/`gen_expr`/
        # `_gen_pattern_check` and `CodeBuffer.current_pos`/`positions`.
        self._pos = None
        # M41a: the type parameter names in scope for the function being
        # compiled (its own, its enclosing functions', and the impl's/
        # trait's for a method) -- META records `T` in an annotation as a
        # parameter, not a type name.
        self._tparam_scopes: list = [frozenset()]

    def _temp(self) -> tuple:
        return (0, self.frame_stack[-1].alloc())

    def generate(self, stmts: list) -> CodeBuffer:
        self.buf.temp_starts[0] = self.frame_stack[-1].next_slot
        # M12: hoist every trait-default/impl method closure and its
        # `defmethod` registration BEFORE anything else -- including the M9
        # defer push below -- so every method is registered and callable
        # from the very first top-level statement, regardless of where in
        # the file its `trait`/`impl` block is textually written (mirrors
        # resolve.py's phase-1/3 hoisting). Two separate loops: every
        # closure must exist (loop 1) before any `defmethod` runs (loop 2),
        # since a trait impl's registrations can reference an inherited
        # trait-default slot that a DIFFERENT statement (the `trait`
        # itself) populated.
        # M41b: decorators are evaluated in a phase that needs every
        # function to exist, so in a program that has decorators the
        # closures of the top-level `fn` declarations are created up front
        # too (no observable difference: creating a closure has no effect
        # and nothing can name a function before its declaration).
        phases = self._decorator_phases(stmts)
        if self._hooks:
            self._decorated_structs = {
                stmt.name
                for stmt in stmts
                if isinstance(stmt, StructDecl) and (stmt.decorators or any(stmt.field_decorators))
            }
        if phases:
            for stmt in stmts:
                if self._is_fn_decl(stmt):
                    addr = self.gen_expr(stmt.value)
                    self.buf.emit(("=", addr, None, (0, stmt.address)))
                    self._hoisted_fns.add(id(stmt))
        for stmt in stmts:
            if isinstance(stmt, (TraitDecl, ImplDecl)):
                self._tparam_scopes.append(frozenset(tp.name for tp in stmt.type_params))
                for method in stmt.methods:
                    if method.fn is not None:
                        addr = self.gen_expr(method.fn)
                        self.buf.emit(("=", addr, None, (0, method.slot)))
                self._tparam_scopes.pop()
        for stmt in stmts:
            if isinstance(stmt, ImplDecl):
                for name, slot, is_method in stmt.registrations:
                    self.buf.emit(("defmethod", (0, slot), self._defmethod_args(stmt, name, is_method), None))
        # M25 (docs/MAHC_FORMAT.md #5.5): the top-level program gets the
        # same implicit F-region a function with `defer` anywhere in its
        # own body gets -- wraps EVERYTHING below (the M9 push/drain,
        # every top-level statement, the halt sentinel), so an error
        # unwinding through the program's own scopes still runs their
        # deferred blocks. `_contains_direct_defer` (deep, stops at nested
        # `FnExpr`s) is a different question from `has_defer` below (M9's
        # own, shallow, PER-BLOCK "does this exact block directly contain
        # one" check) -- a top-level `if`/`while`/etc. containing a
        # `defer` needs no top-level `deferpush`/drain of its OWN (that's
        # the `if`/`while` block's own concern, M9), but the program-wide
        # F-region still must exist so unwinding through it drains that
        # block's own already-open scope correctly.
        program_has_defer = _contains_direct_defer(stmts)
        f_region = f_saved = None
        if program_has_defer:
            f_saved = self._temp()
            self.buf.emit(("deferdepth", None, None, f_saved))
            f_region = self._open_region()

        # M9: the top-level statement list is treated exactly like a
        # block's own `stmts` -- push/drain a defer scope only when a
        # top-level `defer` is directly present, so a top-level defer
        # correctly runs at program end, right before the halt sentinel.
        has_defer = any(isinstance(s, DeferStmt) for s in stmts)
        if has_defer:
            self.buf.emit(("deferpush", None, None, None))
            self._defer_depth += 1
        last_position = 0
        for stmt in stmts:
            position = getattr(stmt, "position", None)
            if position is not None:
                last_position = position
            if phases and not self._is_declaration(stmt):
                # M41b: each module's decorator phase goes right before its
                # first statement (or, with none, where its code ends).
                while phases and phases[0][0] <= last_position:
                    self._gen_decorator_phase(phases.pop(0)[1])
            self.gen_stmt(stmt)
        while phases:
            self._gen_decorator_phase(phases.pop(0)[1])
        if has_defer:
            self._emit_defer_unwind(1)
            self._defer_depth -= 1
        self.buf.emit((None, None, None, None))

        if program_has_defer:
            # F_HANDLER: placed after the halt sentinel (docs/MAHC_FORMAT.md
            # #5.5) -- reached only by unwinding (never fallthrough, since
            # `halt` already ended the task's normal execution above it).
            segments = self._close_region(f_region)
            f_handler = self.buf.code_pointer
            err_f = self._temp()
            self._gen_drain(f_saved, err_f)
            self.buf.emit(("throw", err_f, None, None))
            self._emit_handler_entries(segments, f_handler, err_f[1])

        self.buf.global_slot_count = self.frame_stack[-1].next_slot
        return self.buf

    # -- M41b: the decorator phase -------------------------------------------

    @staticmethod
    def _is_fn_decl(stmt) -> bool:
        return isinstance(stmt, LetStmt) and stmt.is_decl and isinstance(stmt.value, FnExpr)

    def _is_declaration(self, stmt) -> bool:
        """What the decorator phase doesn't count as a 'statement': the
        declarations (`fn`, `struct`, `enum`, `trait`, `impl`, `test`)."""
        return self._is_fn_decl(stmt) or isinstance(stmt, (StructDecl, EnumDecl, TraitDecl, ImplDecl, TestDecl))

    def _module_key(self, position):
        return self._pp.map_to_source(position)[0] if self._pp is not None and position is not None else None

    def _defmethod_args(self, impl, name: str, is_method) -> tuple:
        """`defmethod`'s `(type, trait, name, is_method)`: the type is a name,
        or, for a function-item impl (M41c), the target's FnExpr -- lowered to
        `fn#<function index>` once FUNCTIONS indices are known."""
        return (impl.fn_target if impl.fn_target is not None else impl.type_name, impl.trait_name, name, is_method)

    def _decorator_phases(self, stmts: list) -> list:
        """docs/REFLECTION.md (M41b, "Evaluation"): `[(trigger, decorations)]`
        sorted by trigger, one entry per module (source file) that has
        decorated declarations. `decorations` are `(position, target, exprs,
        group)` in source order; `group` (M41c) identifies the declaration
        the target belongs to, whose hook setup follows its last `decorate`;
        `trigger` is the combined-text offset the phase goes
        before -- the position of the module's first statement, or, if it has
        none, the end of its code (the end of its last source segment), so
        the phase then runs right after everything the module declares and
        before the next statement of anything. A module is a source file,
        found with the preprocessor's source map (its code can be split
        around the modules it imports)."""
        by_module: dict = {}

        def add(target, exprs, group) -> None:
            if exprs:
                by_module.setdefault(self._module_key(exprs[0].position), []).append(
                    (exprs[0].position, target, exprs, group)
                )

        def add_fn(fn: FnExpr, slot, impl=None, method=None) -> None:
            group = {"kind": "fn", "fn": fn, "slot": slot, "impl": impl, "method": method, "addrs": {}}
            add(("fn", fn, None), fn.decorators, group)
            for index, decorators in enumerate(fn.param_decorators):
                add(("param", fn, index), decorators, group)

        for stmt in stmts:
            if self._is_fn_decl(stmt):
                add_fn(stmt.value, stmt.address)
            elif isinstance(stmt, StructDecl):
                group = {"kind": "struct", "decl": stmt, "addrs": {}}
                add(("struct", stmt.name, None), stmt.decorators, group)
                for index, decorators in enumerate(stmt.field_decorators):
                    add(("field", stmt.name, index), decorators, group)
            elif isinstance(stmt, EnumDecl):
                group = {"kind": "enum", "addrs": {}}
                add(("enum", stmt.name, None), stmt.decorators, group)
                for index, decorators in enumerate(stmt.variant_decorators):
                    add(("variant", stmt.name, index), decorators, group)
            elif isinstance(stmt, ImplDecl):
                for method in stmt.methods:
                    if method.fn is not None:
                        add_fn(method.fn, method.slot, stmt, method)
        if not by_module:
            return []
        first_statement: dict = {}
        for stmt in stmts:
            position = getattr(stmt, "position", None)
            if not self._is_declaration(stmt) and position is not None:
                first_statement.setdefault(self._module_key(position), position)
        phases = []
        for key, decorations in by_module.items():
            if key in first_statement:
                trigger = first_statement[key]
            elif self._pp is not None:
                trigger = max(seg.start + seg.length for seg in self._pp.segments if seg.path == key)
            else:
                trigger = float("inf")
            phases.append((trigger, sorted(decorations, key=lambda d: d[0])))
        phases.sort(key=lambda phase: phase[0])
        return phases

    def _gen_decorator_phase(self, decorations: list) -> None:
        for i, (_position, target, exprs, group) in enumerate(decorations):
            saved = self.buf.current_pos
            self.buf.current_pos = exprs[0].position
            addrs = tuple(self.gen_expr(expr) for expr in exprs)
            self.buf.emit(("decorate", target, addrs, None))
            group["addrs"][(target[0], target[2])] = addrs
            # M41c: the declaration's hook setup, right after its own decorates
            if self._hooks and (i + 1 == len(decorations) or decorations[i + 1][3] is not group):
                self._gen_hook_setup(group, exprs[0].position)
            self.buf.current_pos = saved

    # -- M41c: hooks -----------------------------------------------------------

    def _hook_callee(self, name: str) -> tuple:
        """The address of one of std:reflect's private helpers from the code
        being generated (a global: depth = the current frame's depth)."""
        return (self.frame_stack[-1].depth, self._hooks[name][1])

    def _hook_call(self, name: str, args: tuple) -> tuple:
        dest = self._temp()
        self.buf.emit(("call", self._hook_callee(name), args, None))
        self.buf.emit(("retval", None, None, dest))
        return dest

    def _const(self, value) -> tuple:
        dest = self._temp()
        self.buf.emit(("ld", value, None, dest))
        return dest

    def _vector_of(self, addrs: tuple) -> tuple:
        dest = self._temp()
        self.buf.emit(("vector", tuple(addrs), None, dest))
        return dest

    @staticmethod
    def _display(name: str) -> str:
        return demangle_message(name)

    def _gen_hook_setup(self, group: dict, position) -> None:
        """docs/REFLECTION.md (M41c, "Setup, in the decorator phase"): after a
        declaration's `decorate`s, hand its decorators to std:reflect's
        helpers, which keep the hooks among them."""
        addrs = group["addrs"]
        if group["kind"] == "struct":
            decl = group["decl"]
            type_value = self._temp()
            self.buf.emit(("loadtype", ("struct", decl.name), None, type_value))
            own = self._vector_of(addrs.get(("struct", None), ()))
            pairs = []
            for index, fname in enumerate(decl.fields):
                if ("field", index) in addrs:
                    pairs.append(self._const(self._display(fname)))
                    pairs.append(self._vector_of(addrs[("field", index)]))
            fields = self._temp()
            self.buf.emit(("map", tuple(pairs), None, fields))
            self._hook_call("__setup_type", (type_value, own, fields))
        elif group["kind"] == "fn":
            fn = group["fn"]
            slot = (0, group["slot"])
            name = self._display(fn.name) if fn.name else ""
            for index in range(len(fn.params)):
                if ("param", index) in addrs:
                    self._hook_call(
                        "__setup_param",
                        (
                            slot,
                            self._const(Decimal(index)),
                            self._const(self._display(fn.params[index])),
                            self._vector_of(addrs[("param", index)]),
                        ),
                    )
            if ("fn", None) in addrs:
                wrapped = self._hook_call(
                    "__wrap_fn", (slot, self._const(name), self._vector_of(addrs[("fn", None)]))
                )
                self.buf.emit(("=", wrapped, None, slot))
                if group["impl"] is not None:
                    # a method: register the wrapped function in its place
                    for mname, mslot, is_method in group["impl"].registrations:
                        if mslot == group["slot"]:
                            self.buf.emit(
                                ("defmethod", slot, self._defmethod_args(group["impl"], mname, is_method), None)
                            )

    def _gen_param_hooks(self, fn: FnExpr) -> None:
        """M41c: WrapParam on every call -- after the arguments are bound and
        the defaults filled, before the body, for each *decorated* parameter:
        `paramhooks` fetches what the setup stored (or `none`), and when there
        is something, the parameter becomes `__run_param(p, data)`."""
        if not self._hooks:
            return
        for index, decorators in enumerate(fn.param_decorators):
            if not decorators:
                continue
            param = (0, fn.param_slots[index])
            data = self._temp()
            self.buf.emit(("paramhooks", (fn, index), None, data))
            skip = self.buf.emit((None, None, None, None))
            result = self._hook_call("__run_param", (param, data))
            self.buf.emit(("=", result, None, param))
            self.buf.emit(("jmpf", data, None, self.buf.code_pointer), address=skip)

    def _gen_struct_hooks(self, value) -> tuple:
        """M41c: after a struct literal of a type that has hooks (decorators
        on itself or a field): the literal's value goes through
        `__run_struct`, which runs the field `set` hooks then the struct's
        `construct` hooks (it may be another value, or a throw)."""
        data = self._temp()
        self.buf.emit(("native", "hooks.of", (value,), data))
        out = self._temp()
        self.buf.emit(("=", value, None, out))
        skip = self.buf.emit((None, None, None, None))
        result = self._hook_call("__run_struct", (out, data))
        self.buf.emit(("=", result, None, out))
        self.buf.emit(("jmpf", data, None, self.buf.code_pointer), address=skip)
        return out

    # -- statements ------------------------------------------------------

    def gen_stmt(self, stmt) -> None:
        # M14: track this node's source position for DEBUG (see `_pos`'s
        # docstring above) -- saved/restored around the whole dispatch so a
        # nested `gen_expr`/`gen_stmt`/`_gen_pattern_check` call temporarily
        # overriding `_pos` for its own subtree doesn't leak back out to
        # whatever this statement emits AFTER that nested call returns.
        saved_pos = self._pos
        position = getattr(stmt, "position", None)
        if position is not None:
            self._pos = position
        self.buf.current_pos = self._pos
        try:
            self._gen_stmt(stmt)
        finally:
            self._pos = saved_pos
            self.buf.current_pos = self._pos

    def _gen_stmt(self, stmt) -> None:
        if isinstance(stmt, LetStmt):
            if id(stmt) in self._hoisted_fns:
                return  # M41b: its closure was created up front
            src = self.gen_expr(stmt.value)
            self.buf.emit(("=", src, None, (0, stmt.address)))
        elif isinstance(stmt, AssignStmt):
            src = self.gen_expr(stmt.value)
            self._gen_store(stmt.target, src)
        elif isinstance(stmt, ExprStmt):
            self.gen_expr(stmt.value)
        elif isinstance(stmt, PrintStmt):
            self._gen_print(stmt)
        elif isinstance(stmt, IfStmt):
            self._gen_if_into(stmt, self._temp())
        elif isinstance(stmt, WhileStmt):
            self._gen_while_into(stmt, self._temp())
        elif isinstance(stmt, ForStmt):
            self._gen_for_into(stmt, self._temp())
        elif isinstance(stmt, MatchStmt):
            self._gen_match_into(stmt, self._temp())
        elif isinstance(stmt, BreakStmt):
            self._gen_break(stmt)
        elif isinstance(stmt, ContinueStmt):
            self._gen_continue(stmt)
        elif isinstance(stmt, ReturnStmt):
            self._gen_return(stmt)
        elif isinstance(stmt, TestDecl):
            # M28: the test's closure goes into its hidden global slot; the
            # TESTS table (docs/MAHC_FORMAT.md #4.9) points the runner there.
            src = self.gen_expr(stmt.fn)
            self.buf.emit(("=", src, None, (0, stmt.slot)))
            self.buf.tests.append((stmt.name, stmt.slot, stmt.position))
        elif isinstance(stmt, StructDecl):
            # purely a resolve-time/compile-time declaration; no runtime code
            self.buf.struct_asts[stmt.name] = stmt
        elif isinstance(stmt, EnumDecl):
            self.buf.enum_asts[stmt.name] = stmt
        elif isinstance(stmt, (TraitDecl, ImplDecl)):
            pass  # M12: method closures + defmethod are hoisted in `generate` above
        elif isinstance(stmt, DeferStmt):
            closure_addr = self.gen_expr(stmt.closure_expr)
            self.buf.emit(("deferadd", closure_addr, None, None))
        else:
            raise AssertionError(f"unhandled statement node {stmt!r}")

    def gen_block(self, block: Block):
        """Compile a block's statements, then its tail expression (if any)
        -- for its side effects, whether or not the caller cares about the
        resulting value. Returns the tail's resulting address if there is
        one, else None (existing statement-position callers that don't
        care about a value can keep ignoring the return value unchanged).

        M9: conditionally pushes/drains a defer scope around the above --
        only when this block DIRECTLY contains at least one `DeferStmt` in
        `block.stmts` (not nested inside a sub-block), so a block with no
        direct defer costs nothing (see `CODE_LIMIT`/no-regression
        requirement in docs/_archive/V2_DESIGN.md's M9 milestone). When present, a
        `deferpush` runs on entry and the block's own scope is drained via
        `_emit_defer_unwind(1)` on normal fallthrough exit; a `return`/
        `break`/`continue` that jumps out of this block drains it (and any
        other currently-open scopes) via `_gen_return`/`_gen_break`/
        `_gen_continue` instead, before actually jumping."""
        has_defer = any(isinstance(s, DeferStmt) for s in block.stmts)
        if has_defer:
            self.buf.emit(("deferpush", None, None, None))
            self._defer_depth += 1
        for stmt in block.stmts:
            self.gen_stmt(stmt)
        tail_addr = None
        if block.tail is not None:
            tail_addr = self.gen_expr(block.tail)
        if has_defer:
            self._emit_defer_unwind(1)
            self._defer_depth -= 1
        return tail_addr

    def _emit_defer_unwind(self, count: int) -> None:
        """M9: emit code to drain and discard `count` currently-open defer
        scopes, innermost (most recently pushed) first -- used before a
        `return`/`break`/`continue` jumps past that many block boundaries,
        and by `gen_block`'s own normal-fallthrough exit (count=1, its own
        scope)."""
        for _ in range(count):
            self._emit_drain_one_defer_scope()

    def _emit_drain_one_defer_scope(self) -> None:
        """M9: emit a small runtime loop: while the top defer scope has a
        pending closure, pop and call it (LIFO within the scope); once
        empty, discard the scope entirely. Reuses the ordinary
        call/ret/retval opcodes -- a deferred closure is invoked exactly
        like any other zero-arg call, its return value simply discarded."""
        loop_start = self.buf.code_pointer
        has_more = self._temp()
        self.buf.emit(("deferpeek", None, None, has_more))
        jmpf_placeholder = self.buf.emit((None, None, None, None))
        closure_addr = self._temp()
        self.buf.emit(("deferpopclosure", None, None, closure_addr))
        self.buf.emit(("call", closure_addr, (), None))
        discard = self._temp()
        self.buf.emit(("retval", None, None, discard))
        self.buf.emit(("jmp", None, None, loop_start))
        end_target = self.buf.code_pointer
        self.buf.emit(("jmpf", has_more, None, end_target), address=jmpf_placeholder)
        self.buf.emit(("deferscopepop", None, None, None))

    # -- M25: regions / handler table (docs/MAHC_FORMAT.md #4.8/#5.3) -----

    def _open_region(self) -> dict:
        region = {"segments": [], "cur_start": self.buf.code_pointer}
        self._open_regions.append(region)
        return region

    def _close_region(self, region: dict) -> list:
        """Finalize `region`'s last open segment and pop it off
        `self._open_regions` -- returns its finished segment list. Does
        NOT touch `self.buf.handlers` yet: the handler pc for a `try`'s
        own region isn't known until after its body compiles (the `jmp`
        past the handler comes first) -- see `_gen_try_into`/`_gen_drain`,
        which call `_emit_handler_entries` themselves once it is."""
        assert self._open_regions[-1] is region, "regions must close in LIFO order"
        self._open_regions.pop()
        if region["cur_start"] is not None and region["cur_start"] != self.buf.code_pointer:
            region["segments"].append((region["cur_start"], self.buf.code_pointer))
        return region["segments"]

    def _emit_handler_entries(self, segments: list, handler: int, slot: int) -> None:
        for start, end in segments:
            self.buf.handlers.append((start, end, handler, slot))

    def _pause_regions(self) -> None:
        """M25: called right before anything of a NESTED function's own
        code is emitted -- close the current segment of every region open
        in the ENCLOSING function (dropping empty ones), without popping
        them (they're still open, just paused across the nested function's
        code -- `_gen_fn_expr` gives the nested function its own, empty
        `_open_regions` list and restores/`_resume_regions`s this one once
        the nested function's code, including its `closure` instruction,
        is fully emitted)."""
        for region in self._open_regions:
            if region["cur_start"] is not None and region["cur_start"] != self.buf.code_pointer:
                region["segments"].append((region["cur_start"], self.buf.code_pointer))
            region["cur_start"] = None

    def _resume_regions(self) -> None:
        for region in self._open_regions:
            region["cur_start"] = self.buf.code_pointer

    def _gen_drain(self, saved, err) -> None:
        """docs/MAHC_FORMAT.md #5.4: run deferred blocks down to `saved`'s
        depth. Self-protecting (region D, handler = its own start): a
        deferred block that itself throws replaces `err` and draining
        continues with the remaining blocks (the later error wins)."""
        drain_start = self.buf.code_pointer
        region = self._open_region()
        cond = self._temp()
        self.buf.emit(("deferabove", saved, None, cond))
        jmpf_placeholder = self.buf.emit((None, None, None, None))
        self._emit_drain_one_defer_scope()
        self.buf.emit(("jmp", None, None, drain_start))
        drain_end = self.buf.code_pointer
        self.buf.emit(("jmpf", cond, None, drain_end), address=jmpf_placeholder)
        segments = self._close_region(region)
        self._emit_handler_entries(segments, drain_start, err[1])

    def _gen_block_into(self, block: Block, dest) -> None:
        """Like gen_block, but always writes the block's value (defaulting
        to `none` if there's no tail) into `dest`."""
        tail_addr = self.gen_block(block)
        if tail_addr is not None:
            self.buf.emit(("=", tail_addr, None, dest))
        else:
            self.buf.emit(("ld", NONE_VALUE, None, dest))

    def _gen_print(self, stmt: PrintStmt) -> None:
        """M16: `print(a, b, ..., sep: expr, end: expr)` -- evaluate every
        positional argument, then `sep` and `end` if written (left to right,
        all before any output, so side effects happen even when `sep` has
        nothing to separate), then compile to a `write` (native `io.write`,
        no newline) per piece: `a`, `sep`, `b`, `sep`, ..., last arg, `end`.
        `sep` defaults to `" "`, `end` to `"\n"`; an unwritten default that
        would never be written (`sep` with fewer than two arguments) isn't
        loaded at all."""
        arg_addrs = [self.gen_expr(arg) for arg in stmt.args]
        sep_addr = None
        if stmt.sep is not None or len(arg_addrs) > 1:
            sep_addr = self._gen_print_option(stmt.sep, " ")
        end_addr = self._gen_print_option(stmt.end, "\n")
        for index, addr in enumerate(arg_addrs):
            if index > 0:
                self.buf.emit(("write", sep_addr, None, None))
            self.buf.emit(("write", addr, None, None))
        self.buf.emit(("write", end_addr, None, None))

    def _gen_print_option(self, expr, default_text: str) -> tuple:
        if expr is not None:
            return self.gen_expr(expr)
        tmp = self._temp()
        self.buf.emit(("ld", default_text, None, tmp))
        return tmp

    def _gen_atomic(self, expr: AtomicExpr) -> tuple:
        """M45 (docs/_archive/contracts/M45_atomic.md #8.6): `atomic { body }` -- the
        body's closure is called between `atomicbegin` and `atomicend`; only
        the call and its `retval` are in a handler region, whose handler
        runs `atomicabort` and re-throws (so `atomicbegin`/`atomicend`
        errors go to the enclosing handlers)."""
        dest = self._temp()
        closure = self.gen_expr(expr.closure)
        self.buf.emit(("atomicbegin", None, None, None))
        err = self._temp()
        region = self._open_region()
        self.buf.emit(("call", closure, (), None))
        value = self._temp()
        self.buf.emit(("retval", None, None, value))
        segments = self._close_region(region)
        self.buf.emit(("atomicend", None, None, None))
        self.buf.emit(("=", value, None, dest))
        skip = self.buf.emit((None, None, None, None))
        handler = self.buf.code_pointer
        self._emit_handler_entries(segments, handler, err[1])
        self.buf.emit(("atomicabort", None, None, None))
        self.buf.emit(("throw", err, None, None))
        self.buf.emit(("jmp", None, None, self.buf.code_pointer), address=skip)
        return dest

    def _gen_store(self, target, src_addr) -> None:
        if isinstance(target, Ident):
            self.buf.emit(("=", src_addr, None, target.address))
        elif isinstance(target, FieldAccess):
            obj_addr = self.gen_expr(target.obj)
            if self._hooks:
                # M41c: WrapField on assignment -- the object's type isn't known
                # here, so ask the VM (`hooks.of`) and run the field's hooks
                # when it has any.
                value = self._temp()
                self.buf.emit(("=", src_addr, None, value))
                data = self._temp()
                self.buf.emit(("native", "hooks.of", (obj_addr,), data))
                skip = self.buf.emit((None, None, None, None))
                result = self._hook_call(
                    "__run_field", (obj_addr, data, self._const(self._display(target.field)), value)
                )
                self.buf.emit(("=", result, None, value))
                self.buf.emit(("jmpf", data, None, self.buf.code_pointer), address=skip)
                src_addr = value
            self.buf.emit(("setfield", obj_addr, target.field, src_addr))
        elif isinstance(target, Index):
            # M19: `obj[key] = v` is `IndexAssign.index_assign(obj, key, v)`.
            obj_addr = self.gen_expr(target.obj)
            key_addr = self.gen_expr(target.key)
            self.buf.emit(
                ("callmethod", obj_addr, ("index_assign", (key_addr, src_addr), "IndexAssign", target.position), None)
            )
            self.buf.emit(("retval", None, None, self._temp()))
        else:
            raise AssertionError(f"unhandled assignment target {target!r}")

    def _gen_if_into(self, stmt: IfStmt, dest) -> None:
        end_jumps = []
        branches = [(stmt.cond, stmt.then)] + list(stmt.elifs)
        for cond, block in branches:
            cond_addr = self.gen_expr(cond)
            jmpf_placeholder = self.buf.emit((None, None, None, None))
            self._gen_block_into(block, dest)
            end_jumps.append(self.buf.emit((None, None, None, None)))
            self.buf.emit(("jmpf", cond_addr, None, self.buf.code_pointer), address=jmpf_placeholder)
        if stmt.else_ is not None:
            self._gen_block_into(stmt.else_, dest)
        else:
            self.buf.emit(("ld", NONE_VALUE, None, dest))  # no else -> none if nothing matched
        end_target = self.buf.code_pointer
        for addr in end_jumps:
            self.buf.emit(("jmp", None, None, end_target), address=addr)

    def _gen_while_into(self, stmt: WhileStmt, dest) -> None:
        """A loop's value is the value of the `break` that ended it, or
        `none` -- `dest` starts as `none` and only a `break value` (see
        `_gen_break`) overwrites it on its way out."""
        self.buf.emit(("ld", NONE_VALUE, None, dest))
        cond_check_addr = self.buf.code_pointer
        loop_ctx = self._push_loop(cond_check_addr, dest)
        cond_addr = self.gen_expr(stmt.cond)
        jmpf_placeholder = self.buf.emit((None, None, None, None))
        self.gen_block(stmt.body)
        self.buf.emit(("jmp", None, None, cond_check_addr))
        end_target = self.buf.code_pointer
        self.buf.emit(("jmpf", cond_addr, None, end_target), address=jmpf_placeholder)
        self._pop_loop(loop_ctx, end_target)

    def _gen_for_into(self, stmt: ForStmt, dest) -> None:
        """`for let v, let i in xs { body }` -- no desugaring into other AST
        nodes, just the planned protocol calls (docs/TRAITS.md):

            dest = none; it = Iterable.iter(xs); counter = 0
          top:
            item = Iterator.next(it)
            if item isn't `some(_)`: goto end
            v = item.value; i = counter; counter = counter + 1
            body; goto top
          end:

        Both calls are trait-restricted `callmethod`s, so a non-Iterable
        gets "'X' does not implement trait 'Iterable'". `continue` jumps to
        `top`; `break` to `end`. Direct bounded ranges can step with ordinary
        arithmetic once the prelude has validated their endpoints."""
        inclusive = self._direct_range_inclusive(stmt.iterable)
        self.buf.emit(("ld", NONE_VALUE, None, dest))
        source = self.gen_expr(stmt.iterable)
        it = self._temp()
        self.buf.emit(("callmethod", source, ("iter", (), "Iterable", stmt.position), None))
        self.buf.emit(("retval", None, None, it))

        counter = self._const(Decimal(0)) if stmt.index_address is not None else None
        one = self._const(Decimal(1)) if inclusive is not None or counter is not None else None
        value = (0, stmt.value_address)
        if inclusive is not None:
            current, end, fast = self._range_loop_state(it)
            skip_fallback = self.buf.emit((None, None, None, None))
            fallback = self.buf.code_pointer
            slow_exit = self._emit_iterator_step(it, value, stmt.position)
            slow_to_body = self.buf.emit((None, None, None, None))

        top = self.buf.code_pointer
        loop_ctx = self._push_loop(top, dest)
        if inclusive is None:
            exit_jump, cond = self._emit_iterator_step(it, value, stmt.position)
            exits = [(exit_jump, cond)]
        else:
            self.buf.emit(("jmp", None, None, top), address=skip_fallback)
            self.buf.emit(("jmpf", fast, None, fallback))
            more = self._temp()
            self.buf.emit(("le" if inclusive else "lt", current, end, more))
            fast_exit = self.buf.emit((None, None, None, None))
            self.buf.emit(("=", current, None, value))
            # The prelude increments before yielding, including on the last step.
            self.buf.emit(("+", current, one, current))
            self.buf.emit(("jmp", None, None, self.buf.code_pointer), address=slow_to_body)
            exits = [slow_exit, (fast_exit, more)]

        if counter is not None:
            self.buf.emit(("=", counter, None, (0, stmt.index_address)))
            self.buf.emit(("+", counter, one, counter))
        self.gen_block(stmt.body)
        self.buf.emit(("jmp", None, None, top))
        end_target = self.buf.code_pointer
        for jump, cond in exits:
            self.buf.emit(("jmpf", cond, None, end_target), address=jump)
        self._pop_loop(loop_ctx, end_target)

    def _emit_iterator_step(self, it, value, position: int) -> tuple:
        item = self._temp()
        self.buf.emit(("callmethod", it, ("next", (), "Iterator", position), None))
        self.buf.emit(("retval", None, None, item))
        is_some = self._temp()
        self.buf.emit(("matchtag", item, ("enum", "Option", "some"), is_some))
        exit_jump = self.buf.emit((None, None, None, None))
        self.buf.emit(("getfield", item, "value", value))
        return exit_jump, is_some

    def _direct_range_inclusive(self, expr) -> bool | None:
        # Range syntax produces this prelude struct with synthetic field
        # positions. The resolver reserves its type and trait implementation.
        if (
            self._pp is not None
            and self._pp.prelude_start is not None
            and not self._hooks
            and isinstance(expr, StructLit)
            and expr.type_name == "Range"
            and not expr.field_name_positions
            and len(expr.fields) == 3
            and expr.fields[2][0] == "inclusive"
            and isinstance(expr.fields[2][1], BoolLit)
        ):
            return expr.fields[2][1].value
        return None

    def _range_loop_state(self, iterator) -> tuple:
        current, end = self._temp(), self._temp()
        self.buf.emit(("getfield", iterator, "current", current))
        self.buf.emit(("getfield", iterator, "end", end))
        # Numeric range checks reject other value types without raising.
        # Every yielded value lies between current and end.
        bound = self._const(_INLINE_RANGE_LIMIT.copy_negate())
        fast = self._temp()
        self.buf.emit(("matchrange", current, (bound, None, False), fast))
        skip_upper = self.buf.emit((None, None, None, None))
        self.buf.emit(("ld", _INLINE_RANGE_LIMIT, None, bound))
        self.buf.emit(("matchrange", end, (None, bound, True), fast))
        self.buf.emit(("jmpf", fast, None, self.buf.code_pointer), address=skip_upper)
        return current, end, fast

    def _push_loop(self, continue_target: int, dest) -> dict:
        # M9: snapshot the defer depth as of loop entry (before the body's
        # own possible push) so break/continue know exactly how many
        # scopes opened *inside* this loop iteration need draining --
        # never more than that, and never scopes belonging to an
        # enclosing block/function.
        loop_ctx = {
            "continue_target": continue_target,
            "break_placeholders": [],
            "defer_depth_at_entry": self._defer_depth,
            "dest": dest,
        }
        self._while_stack.append(loop_ctx)
        return loop_ctx

    def _pop_loop(self, loop_ctx: dict, end_target: int) -> None:
        for addr in loop_ctx["break_placeholders"]:
            self.buf.emit(("jmp", None, None, end_target), address=addr)
        self._while_stack.pop()

    def _gen_match_into(self, stmt: MatchStmt, dest) -> None:
        scrutinee_addr = self.gen_expr(stmt.scrutinee)
        end_jumps = []
        for arm in stmt.arms:
            failure_jumps = []  # list[(cond_addr, placeholder_addr)]
            self._gen_pattern_check(arm.pattern, scrutinee_addr, failure_jumps)
            if arm.guard is not None:
                # A guard is one more failable check after the pattern's
                # own, with its bindings already stored.
                guard_addr = self.gen_expr(arm.guard)
                failure_jumps.append((guard_addr, self.buf.emit((None, None, None, None))))
            self._gen_block_into(arm.body, dest)
            end_jumps.append(self.buf.emit((None, None, None, None)))
            next_arm_target = self.buf.code_pointer
            for cond_addr, placeholder in failure_jumps:
                self.buf.emit(("jmpf", cond_addr, None, next_arm_target), address=placeholder)
        self.buf.emit(("matchfail", None, None, stmt.position))
        end_target = self.buf.code_pointer
        for addr in end_jumps:
            self.buf.emit(("jmp", None, None, end_target), address=addr)

    def _gen_try_into(self, expr: TryExpr, dest) -> None:
        """docs/MAHC_FORMAT.md #5.2: `saved`/`err` are temps; the body's
        own region R covers exactly the protected span (`expr.body`).
        Once it closes, the handler's own pc is known, so its entries can
        be emitted immediately (before compiling the handler's own code,
        which may itself open further regions -- DRAIN's region D, or a
        nested `try`'s own R -- all of which close, and emit THEIR
        entries, before this call returns, giving the required innermost-
        first order in `self.buf.handlers`)."""
        saved = self._temp()
        self.buf.emit(("deferdepth", None, None, saved))
        err = self._temp()
        region = self._open_region()
        if isinstance(expr.body, Block):
            self._gen_block_into(expr.body, dest)
        else:
            body_addr = self.gen_expr(expr.body)
            self.buf.emit(("=", body_addr, None, dest))
        segments = self._close_region(region)
        end_jumps = [self.buf.emit((None, None, None, None))]
        handler_target = self.buf.code_pointer
        self._emit_handler_entries(segments, handler_target, err[1])
        self._gen_drain(saved, err)
        if expr.fallback is not None:
            fallback_addr = self.gen_expr(expr.fallback)
            self.buf.emit(("=", fallback_addr, None, dest))
        else:
            for arm in expr.arms:
                failure_jumps = []  # list[(cond_addr, placeholder_addr)]
                self._gen_pattern_check(arm.pattern, err, failure_jumps)
                if arm.guard is not None:
                    guard_addr = self.gen_expr(arm.guard)
                    failure_jumps.append((guard_addr, self.buf.emit((None, None, None, None))))
                self._gen_block_into(arm.body, dest)
                end_jumps.append(self.buf.emit((None, None, None, None)))
                next_arm_target = self.buf.code_pointer
                for cond_addr, placeholder in failure_jumps:
                    self.buf.emit(("jmpf", cond_addr, None, next_arm_target), address=placeholder)
            # No arm matched -- re-throw the (possibly DRAIN-replaced) error.
            self.buf.emit(("throw", err, None, None))
        end_target = self.buf.code_pointer
        for addr in end_jumps:
            self.buf.emit(("jmp", None, None, end_target), address=addr)

    def _gen_pattern_check(self, pattern, value_addr, failure_jumps: list) -> None:
        """Emit checks for `pattern` against the value at `value_addr`,
        appending `(cond_addr, placeholder_addr)` to `failure_jumps` for
        every check that can fail. Recurses into struct/enum sub-patterns
        using the SAME `failure_jumps` list threaded through the whole
        walk of one arm's pattern -- see this module's docstring for why
        that single shared list is what gives correct short-circuit AND
        semantics at arbitrary nesting depth."""
        # M14: see `gen_stmt`'s identical wrapper for why this saves/sets/
        # restores `_pos` around the whole dispatch (including the
        # recursive calls for struct/enum sub-patterns below).
        saved_pos = self._pos
        position = getattr(pattern, "position", None)
        if position is not None:
            self._pos = position
        self.buf.current_pos = self._pos
        try:
            self._gen_pattern_check_impl(pattern, value_addr, failure_jumps)
        finally:
            self._pos = saved_pos
            self.buf.current_pos = self._pos

    def _gen_pattern_check_impl(self, pattern, value_addr, failure_jumps: list) -> None:
        if isinstance(pattern, WildcardPat):
            return
        if isinstance(pattern, BindPat):
            self.buf.emit(("=", value_addr, None, (0, pattern.address)))
            return
        if isinstance(pattern, (NumberLit, StringLit, BoolLit)):
            lit_addr = self.gen_expr(pattern)
            cond = self._temp()
            self.buf.emit(("eq", value_addr, lit_addr, cond))
            placeholder = self.buf.emit((None, None, None, None))
            failure_jumps.append((cond, placeholder))
            return
        if isinstance(pattern, RangePat):
            # M17: `matchrange` -- see docs/MAHC_FORMAT.md #4.6/#6.3. Each
            # present bound is loaded into a temp first (like the literal-
            # pattern case above); an absent bound stays `None`, encoded as
            # operand kind `A?`'s "absent" marker.
            lo_addr = self.gen_expr(pattern.lo) if pattern.lo is not None else None
            hi_addr = self.gen_expr(pattern.hi) if pattern.hi is not None else None
            cond = self._temp()
            self.buf.emit(("matchrange", value_addr, (lo_addr, hi_addr, pattern.inclusive), cond))
            placeholder = self.buf.emit((None, None, None, None))
            failure_jumps.append((cond, placeholder))
            return
        if isinstance(pattern, (StructPat, EnumPat)):
            cond = self._temp()
            if isinstance(pattern, StructPat):
                self.buf.emit(("matchtag", value_addr, ("struct", pattern.type_name, None), cond))
            else:
                self.buf.emit(
                    ("matchtag", value_addr, ("enum", pattern.type_name, pattern.variant), cond)
                )
            placeholder = self.buf.emit((None, None, None, None))
            failure_jumps.append((cond, placeholder))
            for field_name, sub_pattern in pattern.fields:
                field_addr = self._temp()
                self.buf.emit(("getfield", value_addr, field_name, field_addr))
                self._gen_pattern_check(sub_pattern, field_addr, failure_jumps)
            return
        if isinstance(pattern, TypePat):
            # M25 (docs/MAHC_FORMAT.md #5.6/#6.3): `matchtype` -- like the
            # struct/enum case above but with no fields to recurse into.
            cond = self._temp()
            self.buf.emit(("matchtype", value_addr, pattern.type_name, cond))
            placeholder = self.buf.emit((None, None, None, None))
            failure_jumps.append((cond, placeholder))
            if pattern.address is not None:
                self.buf.emit(("=", value_addr, None, (0, pattern.address)))
            return
        raise AssertionError(f"unhandled pattern node {pattern!r}")

    def _gen_break(self, stmt: BreakStmt) -> None:
        if not self._while_stack:
            self._reject_in_detached("break", stmt.position)
            raise Exception(f"'break' used outside a loop at position {stmt.position}")
        loop_ctx = self._while_stack[-1]
        if stmt.value is not None:
            # Evaluated before any defers run, like `return`'s value.
            src = self.gen_expr(stmt.value)
            self.buf.emit(("=", src, None, loop_ctx["dest"]))
        self._emit_defer_unwind(self._defer_depth - loop_ctx["defer_depth_at_entry"])
        placeholder = self.buf.emit((None, None, None, None))
        self._while_stack[-1]["break_placeholders"].append(placeholder)

    def _gen_continue(self, stmt: ContinueStmt) -> None:
        if not self._while_stack:
            self._reject_in_detached("continue", stmt.position)
            raise Exception(f"'continue' used outside a loop at position {stmt.position}")
        self._emit_defer_unwind(self._defer_depth - self._while_stack[-1]["defer_depth_at_entry"])
        target = self._while_stack[-1]["continue_target"]
        self.buf.emit(("jmp", None, None, target))

    def _reject_in_detached(self, keyword: str, position) -> None:
        """A `detach`ed non-call expression runs inside a synthesized
        closure (see the parser's `_parse_detach`), so a `return`/`break`/
        `continue` directly in it can't reach the enclosing function or
        loop. Reject it rather than letting `return` quietly settle the
        Promise or `break` report a misleading "outside a loop"."""
        if self._fn_stack and self._fn_stack[-1].detached:
            raise Exception(
                f"'{keyword}' can't leave a detached expression at position {position} "
                f"(it runs as its own task)"
            )
        if self._fn_stack and self._fn_stack[-1].atomic:
            # M45 E8: the body is a synthesized closure.
            raise Exception(
                f"'{keyword}' can't leave an 'atomic {{ }}' block at position {position} (use the block's value instead)"
            )

    def _gen_return(self, stmt: ReturnStmt) -> None:
        self._reject_in_detached("return", stmt.position)
        if self._fn_depth == 0:
            raise Exception(f"return keyword used outside function at position {stmt.position}")
        if stmt.value is not None:
            src = self.gen_expr(stmt.value)
        else:
            src = self._temp()
            self.buf.emit(("ld", NONE_VALUE, None, src))
        # M9: unwind ALL currently-open scopes, relative to the current
        # function, after computing the return value but before actually
        # returning -- `self._defer_depth` is reset to 0 at the start of
        # each function's own body by `_gen_fn_expr`, so this never tries
        # to unwind an outer function's or enclosing while-loop's scopes.
        self._emit_defer_unwind(self._defer_depth)
        self.buf.emit(("ret", src, None, None))

    # -- expressions -------------------------------------------------------

    def gen_expr(self, expr) -> tuple:
        # M14: see `gen_stmt`'s identical wrapper for why this saves/sets/
        # restores `_pos` around the whole dispatch.
        saved_pos = self._pos
        position = getattr(expr, "position", None)
        if position is not None:
            self._pos = position
        self.buf.current_pos = self._pos
        try:
            return self._gen_expr(expr)
        finally:
            self._pos = saved_pos
            self.buf.current_pos = self._pos

    def _gen_expr(self, expr) -> tuple:
        if isinstance(expr, ErrorNode):
            # M6: substitute `none`, the same default already used for a
            # function's implicit return and a semicolon-terminated block's
            # value -- mah.py never actually reaches codegen with a
            # non-empty parser.errors list (it refuses to build/run first),
            # so this only matters for a caller (the LSP) that compiles
            # past parse errors on purpose for other analysis.
            tmp = self._temp()
            self.buf.emit(("ld", NONE_VALUE, None, tmp))
            return tmp
        if isinstance(expr, NumberLit):
            tmp = self._temp()
            self.buf.emit(("ld", expr.value, None, tmp))
            return tmp
        if isinstance(expr, StringLit):
            tmp = self._temp()
            self.buf.emit(("ld", expr.value, None, tmp))
            return tmp
        if isinstance(expr, BoolLit):
            tmp = self._temp()
            self.buf.emit(("ld", expr.value, None, tmp))
            return tmp
        if isinstance(expr, Ident):
            if expr.type_value is not None:
                # M41a: a bare type name -- `loadtype` (docs/MAHC_FORMAT.md #4.6).
                dest = self._temp()
                self.buf.emit(("loadtype", expr.type_value, None, dest))
                return dest
            return expr.address
        if isinstance(expr, SpreadArg):
            raise AssertionError("a spread argument outside a call's argument list")
        if isinstance(expr, Unary):
            src = self.gen_expr(expr.operand)
            tmp = self._temp()
            op = "neg" if expr.op == "-" else "not"
            self.buf.emit((op, src, None, tmp))
            return tmp
        if isinstance(expr, Binary):
            left = self.gen_expr(expr.lhs)
            right = self.gen_expr(expr.rhs)
            tmp = self._temp()
            self.buf.emit((expr.op, left, right, tmp))
            return tmp
        if isinstance(expr, Call):
            if expr.builtin == "input":
                # M33: a bare `input(prompt)` auto-awaits its Promise, like a
                # bare `sleep_async(ms)` (`detach input()` doesn't: see the
                # DetachExpr case).
                promise = self._gen_input_promise(expr)
                dest = self._temp()
                self.buf.emit(("await", promise, None, dest))
                return dest
            if expr.builtin is not None:
                # M27: an unbound `sin(x)`/`cos(x)` -- the same code the
                # pre-M27 keyword forms produced.
                node = (SinExpr if expr.builtin == "sin" else CosExpr)(arg=expr.args[0], position=expr.position)
                return self.gen_expr(node)
            return self._gen_call(expr)
        if isinstance(expr, SinExpr):
            src = self.gen_expr(expr.arg)
            tmp = self._temp()
            self.buf.emit(("sin", src, None, tmp))
            return tmp
        if isinstance(expr, CosExpr):
            src = self.gen_expr(expr.arg)
            tmp = self._temp()
            self.buf.emit(("cos", src, None, tmp))
            return tmp
        if isinstance(expr, DetachExpr) and expr.thread is not None:
            # M44: `detach(t) expr` -- queue the synthesized closure as a job
            # on `t` (std:thread's `thread.submit` native).
            thread_addr = self.gen_expr(expr.thread)
            callee_addr = self.gen_expr(expr.call.callee)
            args = self._temp()
            self.buf.emit(("vector", (), None, args))
            dest = self._temp()
            self.buf.emit(("native", "thread.submit", (thread_addr, callee_addr, args), dest))
            return dest
        if isinstance(expr, AtomicExpr):
            return self._gen_atomic(expr)
        if isinstance(expr, RetryExpr):
            # M45: like `throw`, never falls through.
            self.buf.emit(("retry", None, None, None))
            return self._temp()
        if isinstance(expr, DetachExpr):
            if isinstance(expr.call, Call) and expr.call.builtin == "input":
                # M33: `detach input(prompt)` -- the still-pending Promise
                # itself, so other tasks and timers run while the line is
                # read (like `detach sleep_async(ms)`, no Task is needed).
                return self._gen_input_promise(expr.call)
            if isinstance(expr.call, SleepAsyncExpr):
                # `detach sleep_async(ms)`: unlike a bare `sleep_async(ms)`
                # (see the SleepAsyncExpr case below, which auto-awaits
                # itself), detaching it explicitly opts back OUT of that --
                # sleep_async isn't a real Closure call in the first place
                # (it's a dedicated builtin opcode), so there's no Task to
                # spin up here; "detaching" it is purely a codegen-time
                # choice of which instructions to emit: just the raw
                # `sleepasync` opcode, handing back a still-pending Promise
                # for the caller to `.await` whenever it's ready to.
                src = self.gen_expr(expr.call.arg)
                dest = self._temp()
                self.buf.emit(("sleepasync", src, None, dest))
                return dest
            if isinstance(expr.call, MethodCall):
                # M13: `detach obj.method(args)` -- see this module's
                # docstring and `_gen_detach_method_call`.
                return self._gen_detach_method_call(expr.call)
            call = expr.call
            callee_addr = self.gen_expr(call.callee)
            arg_addrs = tuple(self.gen_expr(a) for a in call.args)
            dest = self._temp()
            if not call.kwargs:
                self.buf.emit(("detach", callee_addr, arg_addrs, dest))
            else:
                kw_names, kw_addrs = self._gen_kwargs(call.kwargs)
                self.buf.emit(("detachkw", callee_addr, (arg_addrs + kw_addrs, kw_names), dest))
            return dest
        if isinstance(expr, SleepAsyncExpr):
            # Bare (non-detached) `sleep_async(ms)` auto-awaits its own
            # Promise immediately -- `.await` is only needed once you've
            # explicitly `detach`ed something (see the DetachExpr case
            # above), matching how an ordinary function call already
            # blocks synchronously for its result unless detached. This is
            # a plain two-instruction sequence, not a new mechanism: the
            # exact same `sleepasync`+`await` opcodes a hand-written
            # `sleep_async(ms).await` would already compile to.
            src = self.gen_expr(expr.arg)
            promise_dest = self._temp()
            self.buf.emit(("sleepasync", src, None, promise_dest))
            dest = self._temp()
            self.buf.emit(("await", promise_dest, None, dest))
            return dest
        if isinstance(expr, FnExpr):
            return self._gen_fn_expr(expr)
        if isinstance(expr, StructLit):
            pairs = tuple((name, self.gen_expr(value_expr)) for name, value_expr in expr.fields)
            dest = self._temp()
            self.buf.emit(("struct", expr.type_name, pairs, dest))
            if expr.type_name in self._decorated_structs:
                return self._gen_struct_hooks(dest)
            return dest
        if isinstance(expr, FieldAccess):
            if expr.enum_unit_type is not None:
                dest = self._temp()
                self.buf.emit(("enum", expr.enum_unit_type, (expr.field, ()), dest))
                return dest
            obj_addr = self.gen_expr(expr.obj)
            dest = self._temp()
            if expr.field == "await":
                self.buf.emit(("await", obj_addr, None, dest))
            else:
                self.buf.emit(("getfield", obj_addr, expr.field, dest))
            return dest
        if isinstance(expr, EnumLit):
            if expr.type_name == "Option" and expr.variant == "none":
                # Keep `none` a true, single, reused singleton (see
                # runtime_values.NONE_VALUE and docs/_archive/V2_DESIGN.md's
                # "Built-in `some`/`none`") rather than allocating a fresh
                # but value-equal EnumInstance("Option", "none", {}) every
                # time -- identity-based checks elsewhere (`val is
                # NONE_VALUE`, e.g. the implicit-return path just below)
                # depend on there being exactly one such object.
                dest = self._temp()
                self.buf.emit(("ld", NONE_VALUE, None, dest))
                return dest
            pairs = tuple((name, self.gen_expr(value_expr)) for name, value_expr in expr.fields)
            dest = self._temp()
            self.buf.emit(("enum", expr.type_name, (expr.variant, pairs), dest))
            return dest
        if isinstance(expr, MethodCall):
            return self._gen_method_call(expr)
        if isinstance(expr, IfStmt):
            dest = self._temp()
            self._gen_if_into(expr, dest)
            return dest
        if isinstance(expr, MatchStmt):
            dest = self._temp()
            self._gen_match_into(expr, dest)
            return dest
        if isinstance(expr, WhileStmt):
            dest = self._temp()
            self._gen_while_into(expr, dest)
            return dest
        if isinstance(expr, VectorLit):
            # M19: `vector` -- docs/MAHC_FORMAT.md #6.9.
            items = tuple(self.gen_expr(item) for item in expr.items)
            dest = self._temp()
            self.buf.emit(("vector", items, None, dest))
            return dest
        if isinstance(expr, MapLit):
            # M19: `map` takes the keys and values interleaved, k1 v1 k2 v2.
            flat = []
            for key, value in expr.pairs:
                flat.append(self.gen_expr(key))
                flat.append(self.gen_expr(value))
            dest = self._temp()
            self.buf.emit(("map", tuple(flat), None, dest))
            return dest
        if isinstance(expr, Index):
            # M19: `obj[key]` is `Index.index(obj, key)`.
            obj_addr = self.gen_expr(expr.obj)
            key_addr = self.gen_expr(expr.key)
            dest = self._temp()
            self.buf.emit(("callmethod", obj_addr, ("index", (key_addr,), "Index", expr.position), None))
            self.buf.emit(("retval", None, None, dest))
            return dest
        if isinstance(expr, ForStmt):
            dest = self._temp()
            self._gen_for_into(expr, dest)
            return dest
        if isinstance(expr, Block):
            dest = self._temp()
            self._gen_block_into(expr, dest)
            return dest
        if isinstance(expr, NativeCall):
            # M27: an `extern fn`'s body -- one `native` instruction.
            args = tuple(self.gen_expr(arg) for arg in expr.args)
            tmp = self._temp()
            self.buf.emit(("native", expr.native, args, tmp))
            return tmp
        if isinstance(expr, ThrowExpr):
            # docs/MAHC_FORMAT.md #5.1: never actually reached -- the
            # returned temp is never written; a never-written slot reads
            # as `none` (#6.1) if anything downstream somehow did read it.
            value_addr = self.gen_expr(expr.value)
            self.buf.emit(("throw", value_addr, None, None))
            return self._temp()
        if isinstance(expr, TryExpr):
            dest = self._temp()
            self._gen_try_into(expr, dest)
            return dest
        raise AssertionError(f"unhandled expression node {expr!r}")

    def _gen_fn_expr(self, fn: FnExpr) -> tuple:
        # M25 (docs/MAHC_FORMAT.md #5.3): pause every region open in the
        # ENCLOSING function before anything of this nested one is
        # emitted -- give this function its own, empty region stack (a
        # handler range must never cover a nested function's body, since
        # "pc range -> same frame" is what makes a handler entry sound
        # without frames knowing their own function).
        self._pause_regions()
        saved_open_regions = self._open_regions
        self._open_regions = []
        skip_placeholder = self.buf.emit((None, None, None, None))
        code_address = self.buf.code_pointer
        enclosing_owner = self.buf.owner
        self.buf.owner = code_address
        self.buf.temp_starts[code_address] = fn.frame_level.next_slot
        self.buf.parents[code_address] = enclosing_owner
        self.frame_stack.append(fn.frame_level)
        self._fn_depth += 1
        self._fn_stack.append(fn)
        # M9: save/reset/restore the defer-depth counter around compiling
        # this function's own body, exactly parallel to frame_stack/
        # _fn_depth above -- essential so a nested function's own return
        # never tries to unwind an OUTER function's or enclosing
        # while-loop's defer scopes.
        saved_defer_depth = self._defer_depth
        self._defer_depth = 0
        # Pre-existing gap, found and fixed while landing M9: `break`/
        # `continue` compiled `self._while_stack[-1]` without ever
        # resetting that stack across a function boundary, so a `break`/
        # `continue` inside a nested `fn`'s body (already legal syntax
        # before M9 -- e.g. `let f = fn() { break; }; f();` inside a
        # `while`) silently targeted the ENCLOSING loop's jump target,
        # corrupting execution at runtime (the jump lands in the outer
        # loop's code with the inner closure's frame still current,
        # never popped via `ret`) instead of raising a clean error. A
        # loop can never actually span a function boundary in Mah, so
        # resetting to `[]` here (parallel to `_defer_depth` above) is
        # correct, not just defensive: it turns that silent corruption
        # into `_gen_break`/`_gen_continue`'s existing clean
        # "used outside a loop" error.
        saved_while_stack = self._while_stack
        self._while_stack = []
        self._tparam_scopes.append(self._tparam_scopes[-1] | frozenset(tp.name for tp in fn.type_params))
        # M25 (docs/MAHC_FORMAT.md #5.5): this function gets an implicit
        # F-region wrapping its ENTIRE body (default-parameter prologue
        # included) iff it contains a `defer` anywhere in its own code --
        # zero extra instructions otherwise, so a defer-free function's
        # bytecode is byte-for-byte unchanged.
        fn_has_defer = _contains_direct_defer(fn.body)
        f_region = f_saved = None
        if fn_has_defer:
            f_saved = self._temp()
            self.buf.emit(("deferdepth", None, None, f_saved))
            f_region = self._open_region()
        # M16: prologue -- for each parameter with a default, right after
        # entering the function and before the body: emit a placeholder
        # `jmpset`, compute the default expression and move it into the
        # parameter's own slot, then backpatch the placeholder to skip
        # straight past that move when the parameter was already bound
        # (its slot holds anything but the ABSENT marker) -- see
        # docs/MAHC_FORMAT.md #6.1. Evaluation order is parameter order,
        # each default resolved (by resolve.py) to see only earlier
        # parameters and outer names, matching this left-to-right emission.
        for index, default_expr in enumerate(fn.defaults):
            if default_expr is None:
                continue
            param_slot = fn.param_slots[index]
            jmpset_placeholder = self.buf.emit((None, None, None, None))
            src = self.gen_expr(default_expr)
            self.buf.emit(("=", src, None, (0, param_slot)))
            self.buf.emit(
                ("jmpset", (0, param_slot), None, self.buf.code_pointer), address=jmpset_placeholder
            )
        self._gen_param_hooks(fn)
        # M5: implicit return of the body block's tail value if it falls
        # off the end -- `none` when there's no tail, a strict superset of
        # M1's "always none" trailer (unconditionally appended, dead code
        # after an explicit early return included, exactly as before).
        tail_addr = self.gen_block(fn.body)
        if tail_addr is None:
            tail_addr = self._temp()
            self.buf.emit(("ld", NONE_VALUE, None, tail_addr))
        self.buf.emit(("ret", tail_addr, None, None))
        if fn_has_defer:
            # F_HANDLER: after the final `ret`, before the skip-jump target
            # -- still part of this function's own code (jumped over by
            # `skip_placeholder`'s backpatch below, reached only by
            # unwinding).
            segments = self._close_region(f_region)
            f_handler = self.buf.code_pointer
            err_f = self._temp()
            self._gen_drain(f_saved, err_f)
            self.buf.emit(("throw", err_f, None, None))
            self._emit_handler_entries(segments, f_handler, err_f[1])
        self._while_stack = saved_while_stack
        self._defer_depth = saved_defer_depth
        tparam_scope = self._tparam_scopes.pop()
        self._fn_depth -= 1
        self._fn_stack.pop()
        slot_count = self.frame_stack.pop().next_slot
        self.buf.emit(("jmp", None, None, self.buf.code_pointer), address=skip_placeholder)
        self.buf.owner = enclosing_owner
        self._open_regions = saved_open_regions
        self._resume_regions()
        dest = self._temp()
        # M16: closure metadata gains the parameter names and per-parameter
        # has-default flags (parallel tuples) -- lower.py's PARAMS section
        # (docs/MAHC_FORMAT.md #4.5a) needs both to bind keyword arguments
        # and know which parameters may be left unbound.
        self.buf.emit(
            (
                "closure",
                code_address,
                (
                    slot_count,
                    len(fn.param_slots),
                    fn.name,
                    tuple(fn.params),
                    tuple(d is not None for d in fn.defaults),
                    # M41a: what META (docs/MAHC_FORMAT.md #4.10) records.
                    (fn, tparam_scope),
                    fn.rest,  # M41c: rest-parameter flags (PARAMS bits 1/2)
                ),
                dest,
            )
        )
        return dest

    def _gen_kwargs(self, kwargs: list) -> tuple:
        """M16: `kwargs` (list[(name, value_expr, name_position)]) -> a
        `(names_tuple, value_addrs_tuple)` pair -- names in source order,
        values evaluated left to right (after every positional argument),
        matching `docs/MAHC_FORMAT.md #4.6`'s `*kw` convention (`kwnames`
        names the LAST `len(kwnames)` entries of the full `args` list)."""
        names = tuple(name for name, _value, _pos in kwargs)
        addrs = tuple(self.gen_expr(value) for _name, value, _pos in kwargs)
        return names, addrs

    def _gen_input_promise(self, expr: Call):
        """M33: `io.read_line(prompt)` -- prints the prompt, then hands back a
        Promise of the next line (docs/MAHC_FORMAT.md #4.4)."""
        if expr.args:
            prompt = self.gen_expr(expr.args[0])
        else:
            prompt = self._temp()
            self.buf.emit(("ld", "", None, prompt))
        dest = self._temp()
        self.buf.emit(("native", "io.read_line", (prompt,), dest))
        return dest

    @staticmethod
    def _has_spread(args: list, kwargs: list) -> bool:
        return any(isinstance(a, SpreadArg) for a in args) or any(name is None for name, _v, _p in kwargs)

    def _gen_spread_args(self, args: list, kwargs: list) -> tuple:
        """M41a: a call with `...xs`/`**m` arguments -- build the Vector of
        positional arguments and the Map of keyword arguments the
        `callspread`/`callmethodspread` opcodes take. Everything is evaluated
        left to right (positional items, then keyword items). The Vector
        starts as the plain items before the first spread; each `...xs` then
        appends a copy of xs's items (`spread`), and a run of plain items
        after it is built as a small Vector and appended the same way. The
        Map works the same with keyword items (a `name: v` item is a one-entry
        Map merged in), so a keyword given twice is caught at run time."""
        vec = self._temp()
        leading = []
        rest = []
        seen_spread = False
        for arg in args:
            if isinstance(arg, SpreadArg):
                seen_spread = True
            (rest if seen_spread else leading).append(arg)
        self.buf.emit(("vector", tuple(self.gen_expr(a) for a in leading), None, vec))
        run: list = []

        def flush_run() -> None:
            if run:
                part = self._temp()
                self.buf.emit(("vector", tuple(run), None, part))
                self.buf.emit(("spread", vec, part, False))
                run.clear()

        for arg in rest:
            if isinstance(arg, SpreadArg):
                flush_run()
                self.buf.emit(("spread", vec, self.gen_expr(arg.value), False))
            else:
                run.append(self.gen_expr(arg))
        flush_run()
        kw_map = self._temp()
        first_spread = next((i for i, (name, _v, _p) in enumerate(kwargs) if name is None), len(kwargs))
        flat = []
        for name, value, _pos in kwargs[:first_spread]:
            key = self._temp()
            self.buf.emit(("ld", name, None, key))
            flat.append(key)
            flat.append(self.gen_expr(value))
        self.buf.emit(("map", tuple(flat), None, kw_map))
        for name, value, _pos in kwargs[first_spread:]:
            if name is None:
                self.buf.emit(("spread", kw_map, self.gen_expr(value.value), True))
            else:
                key = self._temp()
                self.buf.emit(("ld", name, None, key))
                part = self._temp()
                self.buf.emit(("map", (key, self.gen_expr(value)), None, part))
                self.buf.emit(("spread", kw_map, part, True))
        return vec, kw_map

    def _gen_call(self, expr: Call) -> tuple:
        callee_addr = self.gen_expr(expr.callee)
        if self._has_spread(expr.args, expr.kwargs):
            vec, kw_map = self._gen_spread_args(expr.args, expr.kwargs)
            dest = self._temp()
            self.buf.emit(("callspread", callee_addr, (vec, kw_map), None))
            self.buf.emit(("retval", None, None, dest))
            return dest
        arg_addrs = tuple(self.gen_expr(a) for a in expr.args)
        dest = self._temp()
        if not expr.kwargs:
            self.buf.emit(("call", callee_addr, arg_addrs, None))
        else:
            kw_names, kw_addrs = self._gen_kwargs(expr.kwargs)
            self.buf.emit(("callkw", callee_addr, (arg_addrs + kw_addrs, kw_names), None))
        self.buf.emit(("retval", None, None, dest))
        return dest

    def _gen_method_call(self, expr: MethodCall) -> tuple:
        """M12: three shapes, chosen by what the resolver set on `expr` --
        see `ast_nodes.py`'s `MethodCall` docstring and this module's own
        docstring for the `defmethod`/`callmethod` opcode shapes."""
        if self._has_spread(expr.args, expr.kwargs):
            return self._gen_spread_method_call(expr)
        if expr.static_address is not None:
            # `Type.fn(args)` resolved at compile time to a specific hidden
            # global slot -- an ordinary `call`/`callkw`, no runtime
            # dispatch at all.
            arg_addrs = tuple(self.gen_expr(a) for a in expr.args)
            dest = self._temp()
            if not expr.kwargs:
                self.buf.emit(("call", expr.static_address, arg_addrs, None))
            else:
                kw_names, kw_addrs = self._gen_kwargs(expr.kwargs)
                self.buf.emit(("callkw", expr.static_address, (arg_addrs + kw_addrs, kw_names), None))
            self.buf.emit(("retval", None, None, dest))
            return dest
        if expr.trait_name is not None:
            # `Trait.m(recv, ...)` / `BuiltinType.m(recv)` (native impl) --
            # the receiver is `args[0]` (always positional), dispatch
            # restricted to this trait.
            recv = self.gen_expr(expr.args[0])
            rest = tuple(self.gen_expr(a) for a in expr.args[1:])
            dest = self._temp()
            if not expr.kwargs:
                self.buf.emit(("callmethod", recv, (expr.method, rest, expr.trait_name, expr.position), None))
            else:
                kw_names, kw_addrs = self._gen_kwargs(expr.kwargs)
                self.buf.emit(
                    (
                        "callmethodkw",
                        recv,
                        (expr.method, rest + kw_addrs, kw_names, expr.trait_name, expr.position),
                        None,
                    )
                )
            self.buf.emit(("retval", None, None, dest))
            return dest
        if expr.native_inherent:
            # M17: `Type.method(args)` resolved to a native INHERENT method
            # (e.g. `String.len(s)`) -- there's no trait to dispatch
            # through, so this is a plain dynamic `callmethod` on
            # `args[0]`, trait `None` (see `ast_nodes.py`'s
            # `MethodCall.native_inherent` docstring).
            recv = self.gen_expr(expr.args[0])
            rest = tuple(self.gen_expr(a) for a in expr.args[1:])
            dest = self._temp()
            if not expr.kwargs:
                self.buf.emit(("callmethod", recv, (expr.method, rest, None, expr.position), None))
            else:
                kw_names, kw_addrs = self._gen_kwargs(expr.kwargs)
                self.buf.emit(
                    ("callmethodkw", recv, (expr.method, rest + kw_addrs, kw_names, None, expr.position), None)
                )
            self.buf.emit(("retval", None, None, dest))
            return dest
        # Ordinary dynamic method call: `expr.obj.method(args)`, dispatch on
        # the runtime type of `expr.obj`'s value.
        recv = self.gen_expr(expr.obj)
        arg_addrs = tuple(self.gen_expr(a) for a in expr.args)
        dest = self._temp()
        if not expr.kwargs:
            self.buf.emit(("callmethod", recv, (expr.method, arg_addrs, None, expr.position), None))
        else:
            kw_names, kw_addrs = self._gen_kwargs(expr.kwargs)
            self.buf.emit(
                ("callmethodkw", recv, (expr.method, arg_addrs + kw_addrs, kw_names, None, expr.position), None)
            )
        self.buf.emit(("retval", None, None, dest))
        return dest

    def _gen_spread_method_call(self, expr: MethodCall) -> tuple:
        """M41a: a method call with spread arguments -- `callspread` for a
        statically resolved `Type.fn(...)`, else `callmethodspread` (the
        receiver being `args[0]` for `Trait.m(recv, ...)`/a native inherent
        `Type.m(recv, ...)`, which must then be a plain argument)."""
        dest = self._temp()
        if expr.static_address is not None:
            vec, kw_map = self._gen_spread_args(expr.args, expr.kwargs)
            self.buf.emit(("callspread", expr.static_address, (vec, kw_map), None))
            self.buf.emit(("retval", None, None, dest))
            return dest
        if expr.trait_name is not None or expr.native_inherent:
            trait = expr.trait_name if expr.trait_name is not None else None
            if isinstance(expr.args[0], SpreadArg):
                raise SyntaxError(
                    f"the receiver of '{expr.obj.name}.{expr.method}(...)' can't be a spread argument "
                    f"at position {expr.position}"
                )
            recv = self.gen_expr(expr.args[0])
            vec, kw_map = self._gen_spread_args(expr.args[1:], expr.kwargs)
        else:
            trait = None
            recv = self.gen_expr(expr.obj)
            vec, kw_map = self._gen_spread_args(expr.args, expr.kwargs)
        self.buf.emit(("callmethodspread", recv, (expr.method, vec, kw_map, trait, expr.position), None))
        self.buf.emit(("retval", None, None, dest))
        return dest

    def _gen_detach_method_call(self, call: MethodCall) -> tuple:
        """M13: `detach obj.method(args)` / `detach Type.method(args)` /
        `detach Trait.method(recv, ...)` -- mirrors `_gen_method_call`'s
        three shapes, but emits `detach`/`detachmethod` (dest receives a
        Promise, no following `retval`) instead of `call`/`retval` or
        `callmethod`/`retval` -- see this module's docstring."""
        if call.static_address is not None:
            # `detach Type.fn(args)` resolved at compile time to a specific
            # hidden global slot -- an ordinary `detach`/`detachkw`, no
            # runtime dispatch at all (the callee address is just that
            # slot).
            arg_addrs = tuple(self.gen_expr(a) for a in call.args)
            dest = self._temp()
            if not call.kwargs:
                self.buf.emit(("detach", call.static_address, arg_addrs, dest))
            else:
                kw_names, kw_addrs = self._gen_kwargs(call.kwargs)
                self.buf.emit(("detachkw", call.static_address, (arg_addrs + kw_addrs, kw_names), dest))
            return dest
        if call.trait_name is not None:
            # `detach Trait.m(recv, ...)` / `detach BuiltinType.m(recv)`.
            recv = self.gen_expr(call.args[0])
            rest = tuple(self.gen_expr(a) for a in call.args[1:])
            dest = self._temp()
            if not call.kwargs:
                self.buf.emit(("detachmethod", recv, (call.method, rest, call.trait_name, call.position), dest))
            else:
                kw_names, kw_addrs = self._gen_kwargs(call.kwargs)
                self.buf.emit(
                    (
                        "detachmethodkw",
                        recv,
                        (call.method, rest + kw_addrs, kw_names, call.trait_name, call.position),
                        dest,
                    )
                )
            return dest
        if call.native_inherent:
            # M17: `detach Type.method(args)` where the target is a native
            # inherent method -- mirrors the `_gen_method_call` branch
            # above, but `detach`/`detachkw` (no following `retval`).
            recv = self.gen_expr(call.args[0])
            rest = tuple(self.gen_expr(a) for a in call.args[1:])
            dest = self._temp()
            if not call.kwargs:
                self.buf.emit(("detachmethod", recv, (call.method, rest, None, call.position), dest))
            else:
                kw_names, kw_addrs = self._gen_kwargs(call.kwargs)
                self.buf.emit(
                    ("detachmethodkw", recv, (call.method, rest + kw_addrs, kw_names, None, call.position), dest)
                )
            return dest
        # Ordinary dynamic method call: `detach obj.method(args)`.
        recv = self.gen_expr(call.obj)
        arg_addrs = tuple(self.gen_expr(a) for a in call.args)
        dest = self._temp()
        if not call.kwargs:
            self.buf.emit(("detachmethod", recv, (call.method, arg_addrs, None, call.position), dest))
        else:
            kw_names, kw_addrs = self._gen_kwargs(call.kwargs)
            self.buf.emit(
                ("detachmethodkw", recv, (call.method, arg_addrs + kw_addrs, kw_names, None, call.position), dest)
            )
        return dest
