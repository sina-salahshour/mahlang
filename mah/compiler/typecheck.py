"""M22: the static type checker (see docs/TYPES.md).

Runs after `resolve` and before `codegen`, over the same AST, and never
changes anything codegen reads: every result lives on the `Checker`.
Variables are looked up through the resolver's symbol table
(`position_index`), so the checker never re-implements scoping.

Order (docs/TYPES.md's "Items and order"):

1. Declarations: every struct/enum (anywhere in the program) gets its type
   parameters and field types. An unannotated user field gets one inference
   variable shared by the whole program; an unannotated field declared by
   the prelude is `Unknown` (the prelude gets real annotations in M23).
   Top-level non-function `let`s get their type up front (the annotation,
   or a variable), since function bodies may refer to them.
2. Top-level functions (`fn f` / `let f = fn ...`) and user impl/trait
   method bodies, in source order. A reference to a top-level function
   that hasn't been checked yet checks it first, depth-first; a reference
   to one that's in progress (recursion) uses its signature as it is.
   A finished function is generalized: its free inference variables
   created at a deeper level than its definition become type parameters
   (ML-style levels, see types.TVar).
3. The main program: the remaining top-level statements, in order.

Method calls (M23, first slice): every impl/trait method is registered up
front (`_register_methods`) and its body checked on demand like a
top-level function, with `self` typed as the impl's target. `obj.m(...)`
looks `m` up on the receiver's type (inherent impl first, then trait
impls and their defaults, then the native methods of the built-in types);
`Type.f(...)`/`Trait.m(recv, ...)` use the named type's/trait's. An
unbound receiver whose method name exactly one type provides becomes that
type. Indexing uses the receiver's index trait or its declared index bound.
Built-in indexing and `for` over built-in types are typed directly. Other
trait bounds, generic defaults and user `Iterable` impls are unchecked.
The prelude's bodies are unchecked and produce no diagnostics.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass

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
    DeferStmt,
    DetachExpr,
    EnumDecl,
    EnumLit,
    EnumPat,
    ErrorNode,
    ExprStmt,
    FieldAccess,
    FnExpr,
    FnType,
    ForStmt,
    Ident,
    IfStmt,
    ImplDecl,
    Index,
    LetStmt,
    MapLit,
    MatchStmt,
    MethodCall,
    NamedType,
    NullableType,
    NumberLit,
    PrintStmt,
    RangePat,
    ReturnStmt,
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
    VectorLit,
    WhileStmt,
    WildcardPat,
    opens_defer_scope,
)
from .index_ops import READ, WRITE, index_read, index_write
from .iteration import Iteration
from .match_coverage import Coverage, Pattern
from ..preprocessor import std_module_name
from ..project.package_paths import package_of_path
from .types import (
    ALL,
    BOOL,
    BYTES,
    EMPTY,
    NEVER,
    NONE,
    NUMBER,
    PRIMITIVES,
    STRING,
    Scheme,
    UNKNOWN_ERROR,
    ESet,
    TCon,
    TFn,
    TParam,
    TUnknown,
    TVar,
    Unifier,
    free_params,
    free_vars,
    instantiate,
    is_con,
    nullable,
    prune,
    esets,
    show,
    solve,
    subst,
    unknowns,
)

CHECK_LEVELS = ("loose", "strict", "explicit")
DEFAULT_CHECK_LEVEL = "loose"


@dataclass
class TypeDiagnostic:
    # "mismatch": a type error (warning in loose, error in strict/explicit).
    # "unhandled" (M26): an error that can escape to the top of the program,
    # or a function that can throw something its `throws` clause doesn't
    # list -- reported exactly like "mismatch".
    # "implicit": a declaration whose type couldn't be inferred, or a call
    # whose errors couldn't be (reported only at the explicit level).
    # "warning" (M26): reported at every level, but always as a warning
    # (a `catch` arm naming an error type the `try` body never throws).
    kind: str
    message: str  # no position in it
    position: int  # offset in the combined (preprocessed) text
    match_fix: tuple[int, tuple[str, ...]] | None = None

    def text(self) -> str:
        """The message in the compiler's usual `... at position N` form, so
        the existing position mapping and demangling apply to it."""
        return f"{self.message} at position {self.position}"


def check_program(
    program: list, resolver, *, strict_nullability: bool = False, report_unsupported: bool = False,
) -> list[TypeDiagnostic]:
    """Type-check a resolved program. Returns every diagnostic, sorted by
    position, whatever the level; filter with `reportable`."""
    return Checker(
        resolver, strict_nullability=strict_nullability, report_unsupported=report_unsupported,
    ).check(program)


def reportable(diagnostics: list[TypeDiagnostic], level: str) -> list[TypeDiagnostic]:
    """The diagnostics that count at `level`: everything but the
    implicit-Unknown ones at every level; those only at "explicit"."""
    if level == "explicit":
        return list(diagnostics)
    return [d for d in diagnostics if d.kind != "implicit"]


def is_warning(diagnostic: TypeDiagnostic, level: str) -> bool:
    """Whether `diagnostic` is only a warning at `level` (everything is, in
    "loose"); the rest are errors that fail `mah run`/`build`/`check`."""
    return level == "loose" or diagnostic.kind == "warning"


# -- helpers -----------------------------------------------------------------

_ARITH_OPS = {"-", "/", "//", "%", "**"}
_COMPARE_OPS = {"lt": "<", "gt": ">", "le": "<=", "ge": ">="}
_RANGE_TYPES = {"Range", "FromRange", "ToRange"}
_PARAM_NAMES = ["T", "U", "V", "W", "A", "B", "C", "D", "E"]


def _unchecked() -> TUnknown:
    return TUnknown("unchecked")


def _recovery() -> TUnknown:
    return TUnknown("recovery")


def _walk(node):
    """Every AST node reachable from `node` (a node or a list of them)."""
    stack = [node]
    while stack:
        n = stack.pop()
        if isinstance(n, (list, tuple)):
            stack.extend(n)
        elif dataclasses.is_dataclass(n) and not isinstance(n, type):
            yield n
            for f in dataclasses.fields(n):
                value = getattr(n, f.name)
                if isinstance(value, (list, tuple)) or dataclasses.is_dataclass(value):
                    stack.append(value)


class _TypeInfo:
    """A struct's or enum's type parameters and field types. For an enum,
    `variants` maps each variant to its own field dict; for a struct,
    `fields` is the field dict. `inferred` holds the (variant, field) keys
    whose type is a program-wide inference variable (unannotated user
    fields), which get the "sites disagree" treatment."""

    def __init__(self, name: str, params: list):
        self.name = name
        self.params = params
        self.fields: dict = {}
        self.variants: dict = {}
        self.inferred: set = set()
        self.positions: dict = {}  # (variant, field) -> declaration position

    def fresh_args(self, level: int) -> list:
        return [TVar(level) for _ in self.params]


class _Item:
    """A top-level function (`fn f` or `let f = fn ...`)."""

    def __init__(self, stmt: LetStmt):
        self.stmt = stmt
        self.state = "todo"  # "todo" | "busy" | "done"
        self.mono = None  # its signature while it's being checked
        self.scheme = None


class _Method:
    """One impl or trait method, checked on demand like `_Item`."""

    def __init__(self, decl, target, scope: dict, params: list, system: bool):
        self.decl = decl  # MethodDecl
        self.target = target  # `self`'s type (unchecked Unknown in a trait)
        self.scope = scope  # the impl's/trait's own type parameters
        self.params = params  # TParams to quantify besides the method's own
        self.system = system  # declared in the prelude: not checked
        self.state = "todo"  # "todo" | "busy" | "done"
        self.mono = None
        self.scheme = None


class _Loop:
    def __init__(self, var: TVar):
        self.var = var
        self.broke = False


class _FnCtx:
    def __init__(self, ret, acc):
        self.ret = ret
        self.loops: list = []
        # M26: where errors raised right now go -- the function body's own
        # error set, then one more per enclosing `try` body / `detach`.
        self.accs: list = [acc]


def _union_ex(a: frozenset, b: frozenset) -> frozenset:
    """Excluding `a`, then `b`."""
    if "*" in a or "*" in b:
        return ALL
    return a | b


def _meet_ex(a: frozenset, b: frozenset) -> frozenset:
    """What two paths excluding `a` and `b` both exclude."""
    if "*" in a:
        return b
    if "*" in b:
        return a
    return a & b


def _minus_ex(names: frozenset, excluded: frozenset) -> frozenset:
    if "*" in excluded:
        return EMPTY
    return names - excluded


class _Constraint:
    """A pending `+`/`*`/comparison whose operand types aren't known yet
    (docs/TYPES.md's "Pending operator constraints")."""

    __slots__ = ("op", "lhs", "rhs", "result", "position", "done")

    def __init__(self, op, lhs, rhs, result, position):
        self.op = op
        self.lhs = lhs
        self.rhs = rhs
        self.result = result
        self.position = position
        self.done = False


@dataclass(eq=False)
class _PendingIndex:
    receiver: object
    receiver_position: int
    arguments: tuple
    position: int
    write: bool
    bracket: bool
    result: TVar
    errors: ESet
    catches: tuple
    done: bool = False


class Checker:
    def __init__(self, resolver, *, strict_nullability: bool = False, report_unsupported: bool = False):
        self.r = resolver
        self.prelude_start = resolver.prelude_start
        self.u = Unifier()
        self.strict_nullability = strict_nullability
        self.report_unsupported = report_unsupported
        self.user_files: dict = {}
        self.narrowed: dict = {}
        self.captured_writes: set = set()
        self.assigned_symbols: set = set()
        self.level = 0
        self.diagnostics: list[TypeDiagnostic] = []
        # Symbol -> Type or Scheme, for every variable/parameter/binding.
        self.env: dict = {}
        self.items: dict = {}  # Symbol -> _Item
        self.structs: dict = {}  # name -> _TypeInfo
        self.enums: dict = {}  # name -> _TypeInfo
        # Declarations whose final type is checked for implicit Unknowns at
        # the end: (position, description, type).
        self.decls: list = []
        # Declaration name position -> its type (for tests and LSP hover).
        self.decl_types: dict = {}
        # For LSP hover: field-access position -> (the object's type, the
        # field's type), and method-call position -> the called method's
        # instantiated signature (receiver included).
        self.field_types: dict = {}
        self.method_types: dict = {}
        self.index_types: dict = {}  # bracket position -> (trait, method, signature)
        self.index_bounds: dict = {}  # rigid type parameter -> index trait bounds
        self.pending_indexes: list[_PendingIndex] = []
        self.matches: list = []
        # type name -> {"inherent": {name: _Method}, "traits": {trait: {name: _Method}}}
        self.impl_methods: dict = {}
        self.trait_methods: dict = {}  # trait name -> {name: _Method}
        self.fn_stack: list = []
        self.tparams: list = []  # stack of {name: TParam}
        self.self_type = None
        self.cstack: list = [[]]  # pending constraints, one list per level
        self.globals: set = set()  # Symbols of top-level non-function `let`s
        self.main_loops: list = []  # loops in the main program, outside any function
        # M26 (docs/ERRORS.md): error sets. `main_accs` is the main
        # program's accumulator stack (like `_FnCtx.accs`); `sites` are the
        # places errors flow straight into the top of the program:
        # (position, error set, excluded).
        self.main_accs: list = [ESet("acc", 0)]
        self.sites: list = []
        # (inferred error set, sealed error set, position, whose) -- checked
        # once every set is solved. `whose` is a function's name, or None for
        # a value flowing where a written `throws` list is expected.
        self.throw_checks: list = []
        self.unannotated_exports: list[tuple[ESet, int, str]] = []
        self._check_pos = None  # the position `_expect` is checking at
        # (try-body error set, type name, position) per catch arm naming a
        # type, for the "never thrown here" warning.
        self.arm_checks: list = []
        # Where an error the checker can't see through was raised:
        # (position, the try-body error sets enclosing it in its function).
        self.unknown_sites: list = []
        self.catch_all: set = set()  # ids of try-body sets a catch-all handles
        # A catch-all arm's binding -> its try body's error set, so `throw e`
        # re-throws exactly what the body could.
        self.rethrow: dict = {}
        # (type name, position) of every name in a written `throws` list,
        # checked to implement Error once every impl is known.
        self.throws_names: list = []

    # -- entry -----------------------------------------------------------

    def check(self, program: list) -> list[TypeDiagnostic]:
        self._register_types(program)
        self._register_globals(program)
        self._register_methods(program)
        for stmt in program:
            if isinstance(stmt, LetStmt) and self._sym(self._name_pos(stmt)) in self.items:
                self._check_item(self.items[self._sym(self._name_pos(stmt))])
            elif isinstance(stmt, (ImplDecl, TraitDecl)) and not self._in_prelude(stmt.position):
                for method in self._methods_of(stmt):
                    self._method_scheme(method)
        for stmt in program:
            if isinstance(stmt, (StructDecl, EnumDecl, TraitDecl, ImplDecl)):
                continue
            if isinstance(stmt, LetStmt) and self._sym(self._name_pos(stmt)) in self.items:
                continue
            self.u.strict_nullability = self._strict_at(stmt.position)
            self._check_stmt(stmt)
        self.u.strict_nullability = False
        self._check_decorators(program)
        self._finish_constraints()
        self._check_match_coverage()
        self._report_implicit()
        self._report_errors()
        diagnostics = [d for d in self.diagnostics if not self._in_prelude(d.position)]
        diagnostics.sort(key=lambda d: d.position)
        return diagnostics

    def _check_decorators(self, program: list) -> None:
        """M41b: every decorator expression is checked as an expression in
        the top-level scope (parameters aren't in scope for a parameter's).
        Nothing constrains its type."""
        for stmt in program:
            exprs: list = []
            if isinstance(stmt, LetStmt) and isinstance(stmt.value, FnExpr) and stmt.is_decl:
                exprs = [*stmt.value.decorators, *(d for ds in stmt.value.param_decorators for d in ds)]
            elif isinstance(stmt, StructDecl):
                exprs = [*stmt.decorators, *(d for ds in stmt.field_decorators for d in ds)]
            elif isinstance(stmt, EnumDecl):
                exprs = [*stmt.decorators, *(d for ds in stmt.variant_decorators for d in ds)]
            elif isinstance(stmt, ImplDecl) and not self._in_prelude(stmt.position):
                for method in stmt.methods:
                    exprs += [*method.decorators, *(d for ds in method.param_decorators for d in ds)]
            for expr in exprs:
                self._check_expr(expr)

    # -- small utilities -------------------------------------------------

    def _in_prelude(self, position) -> bool:
        return self.prelude_start is not None and position is not None and position >= self.prelude_start

    def _strict_at(self, position: int) -> bool:
        return self.strict_nullability and self._user_source_at(position)

    def _user_source_at(self, position: int) -> bool:
        if self._in_prelude(position):
            return False
        pp = self.r._pp
        if pp is None:
            return True
        path, _ = pp.map_to_source(position)
        if path not in self.user_files:
            self.user_files[path] = std_module_name(path) is None and package_of_path(path) is None
        return self.user_files[path]

    def _require_specific(self, typ, position: int, operation: str) -> bool:
        unknown = prune(typ)
        if not isinstance(unknown, TUnknown) or not self._user_source_at(position):
            return True
        if unknown.kind in ("explicit", "erased"):
            self.diagnostics.append(TypeDiagnostic("implicit", f"Narrow Unknown before {operation}", position))
            return False
        if unknown.kind == "unchecked" and self.report_unsupported:
            self._unsupported(position, f"Cannot establish a type for {operation}")
            return False
        return True

    def _unsupported(self, position: int, message: str):
        if self.report_unsupported and self._user_source_at(position):
            self.diagnostics.append(TypeDiagnostic("implicit", message, position))
            return _recovery()
        return _unchecked()

    def _invalidate_captured(self) -> None:
        for symbol in self.narrowed.keys() & self.captured_writes:
            self.narrowed.pop(symbol, None)

    def _stable_refinements(self):
        return {symbol: t for symbol, t in self.narrowed.items() if symbol not in self.assigned_symbols}

    def _sym(self, position):
        return self.r.position_index.get(position)

    @staticmethod
    def _name_pos(stmt: LetStmt) -> int:
        return stmt.name_position if stmt.name_position is not None else stmt.position

    def _error(self, position: int, message: str) -> None:
        self.diagnostics.append(TypeDiagnostic("mismatch", message, position))

    def _fresh(self) -> TVar:
        return TVar(self.level)

    def _declare(self, symbol, t, position: int, what: str) -> None:
        if symbol is not None:
            self.env[symbol] = t
        self._record(position, what, t)

    def _record(self, position: int, what: str, t) -> None:
        self.decl_types[position] = t
        self.decls.append((position, what, t))

    # -- unification with reporting --------------------------------------

    def _try(self, relation, a, b) -> bool:
        mark = self.u.mark()
        if relation(a, b):
            self.u.commit()
            for source, sealed in self.u.checks:
                self.throw_checks.append((source, sealed, self._check_pos or sealed.position, None))
            self.u.checks = []
            self._after_binding()
            return True
        self.u.rollback(mark)
        self.u.commit()
        return False

    def _try_assign(self, actual, expected) -> bool:
        return self._try(self.u.assign, actual, expected)

    def _try_unify(self, a, b) -> bool:
        return self._try(self.u.unify, a, b)

    def _expect(self, actual, expected, position: int, context: str = "") -> bool:
        """`actual` must be assignable to `expected`; report otherwise."""
        target, source = prune(expected), prune(actual)
        if (
            isinstance(target, TUnknown) and target.kind == "erased" and source is not target
            and not (isinstance(source, TUnknown) and source.kind == "recovery")
        ):
            if self._user_source_at(position):
                self.diagnostics.append(TypeDiagnostic(
                    "implicit", "Cannot assign to a value with an unknown type argument", position,
                ))
                return False
        if not isinstance(target, (TVar, TUnknown)):
            if not self._require_specific(actual, position, f"using it as {show(expected)}"):
                return False
        self._check_pos = position
        strict = self.u.strict_nullability
        checked_unknown = self.u.checked_unknown
        self.u.strict_nullability = self._strict_at(position)
        self.u.checked_unknown = self._user_source_at(position)
        try:
            ok = self._try_assign(actual, expected)
            if not ok and self.u.checked_unknown:
                self.u.checked_unknown = False
                if self._try_assign(actual, expected):
                    context_text = f" {context}" if context else ""
                    self.diagnostics.append(TypeDiagnostic(
                        "implicit",
                        f"Cannot verify assignment{context_text}: expected {show(expected)}, found {show(actual)}",
                        position,
                    ))
                    return False
        finally:
            self.u.strict_nullability = strict
            self.u.checked_unknown = checked_unknown
            self._check_pos = None
        if ok:
            return True
        where = f" {context}" if context else ""
        self._error(position, f"Type mismatch{where}: expected {show(expected)}, found {show(actual)}")
        return False

    def _note_none(self, var) -> None:
        var = prune(var)
        if isinstance(var, TVar):
            self.u.note_none(var)
            self.u.commit()

    # -- operator constraints --------------------------------------------

    def _after_binding(self) -> None:
        for var in self.u.take_bound():
            for c in list(var.constraints):
                if isinstance(c, _PendingIndex):
                    self._retry_index(c)
                elif not c.done:
                    self._retry(c)

    def _resolve_binop(self, op: str, lhs, rhs):
        """None while undecided, ("ok", type) or ("error", message)."""
        L, R = prune(lhs), prune(rhs)
        unknown = L if isinstance(L, TUnknown) else R if isinstance(R, TUnknown) else None
        symbol = _COMPARE_OPS.get(op, op)
        if op == "+":
            if is_con(L, "String") or is_con(R, "String"):
                return ("ok", STRING)
            if unknown is not None:
                return ("ok", unknown)
            if is_con(L, "Number") and is_con(R, "Number"):
                return ("ok", NUMBER)
            # M37: Bytes + Bytes concatenates
            for a, b in ((L, R), (R, L)):
                if is_con(a, "Bytes") and (is_con(b, "Bytes") or (isinstance(b, TVar) and self._try_unify(b, BYTES))):
                    return ("ok", BYTES)
            if isinstance(L, TVar) or isinstance(R, TVar):
                return None
        elif op == "*":
            if is_con(L, "Number") and is_con(R, "Number"):
                return ("ok", NUMBER)
            for s, n in ((L, R), (R, L)):
                if is_con(s, "String") and (is_con(n, "Number") or (isinstance(n, TVar) and self._try_unify(n, NUMBER))):
                    return ("ok", STRING)
            if unknown is not None:
                return ("ok", unknown)
            if isinstance(L, TVar) or isinstance(R, TVar):
                return None
        else:  # comparison
            if unknown is not None:
                return ("ok", BOOL)
            for a, b in ((L, R), (R, L)):
                if (is_con(a, "Number") or is_con(a, "String")) and (b is a or is_con(b, a.name)):
                    return ("ok", BOOL)
                if isinstance(b, TVar) and (is_con(a, "Number") or is_con(a, "String")) and self._try_unify(b, a):
                    return ("ok", BOOL)
            if isinstance(L, TVar) and isinstance(R, TVar):
                return None
        return ("error", f"Can't apply '{symbol}' to {show(L)} and {show(R)}")

    def _binop(self, op: str, lhs, rhs, position: int):
        is_compare = op in _COMPARE_OPS
        outcome = self._resolve_binop(op, lhs, rhs)
        if outcome is None:
            result = BOOL if is_compare else self._fresh()
            c = _Constraint(op, lhs, rhs, result, position)
            self._attach(c)
            self.cstack[-1].append(c)
            return result
        kind, value = outcome
        if kind == "error":
            self._error(position, value)
            return BOOL if is_compare else _recovery()
        return value

    def _attach(self, c: _Constraint) -> None:
        for side in (c.lhs, c.rhs):
            side = prune(side)
            if isinstance(side, TVar) and c not in side.constraints:
                side.constraints.append(c)

    def _retry(self, c: _Constraint) -> None:
        if c.done:
            return
        outcome = self._resolve_binop(c.op, c.lhs, c.rhs)
        if outcome is None:
            self._attach(c)
            return
        c.done = True
        kind, value = outcome
        if kind == "error":
            self._error(c.position, value)
            value = _recovery()
        if c.op not in _COMPARE_OPS:
            self._expect(value, c.result, c.position)

    def _default_constraints(self, constraints: list, level: int | None) -> list:
        """Default the still-open operands of `constraints` created deeper
        than `level` (all of them when `level` is None) to Number; return
        the constraints still open afterwards."""
        still_open = []
        for c in constraints:
            if c.done:
                continue
            for side in (c.lhs, c.rhs):
                side = prune(side)
                if isinstance(side, TVar) and (level is None or side.level > level):
                    self._try_unify(side, NUMBER)
            self._retry(c)
            if not c.done:
                still_open.append(c)
        return still_open

    def _enter_level(self) -> None:
        self.level += 1
        self.cstack.append([])

    def _exit_level(self) -> None:
        constraints = self.cstack.pop()
        self.level -= 1
        still_open = self._default_constraints(constraints, self.level)
        # A constraint that waits on outer variables belongs to the outer
        # level now, and so does its result: it must not be generalized.
        for c in still_open:
            self.u._lower_levels(c.result, self.level)
        self.u.commit()
        self.cstack[-1].extend(still_open)

    def _finish_constraints(self) -> None:
        self._default_constraints(self.cstack[-1], None)
        self.cstack[-1] = []
        for index in self.pending_indexes:
            self._retry_index(index, final=True)

    # -- generalization --------------------------------------------------

    def _generalize(self, sig: TFn, declared: list) -> Scheme:
        """Called right after `_exit_level`, so `self.level` is the level
        the function was defined at."""
        ret = prune(sig.ret)
        if (
            isinstance(ret, TVar)
            and ret.none_seen
            and ret.level > self.level
            and not any(v is ret for p in sig.params for v in free_vars(p))
        ):
            ret.ref = NONE  # nothing but `none` ever returned
        used = {p.name for p in declared}
        params = list(declared)
        for var in free_vars(sig):
            if var.level > self.level:
                param = TParam(self._param_name(used))
                var.ref = param
                params.append(param)
        evars, enodes = self._generalize_esets(sig)
        return Scheme(params, sig, evars, enodes)

    def _generalize_esets(self, sig):
        """M26: the signature's error-set variables created inside the
        function (a callback parameter's, say) are quantified like type
        variables. Every other error set created inside it is flattened in
        place, down to error names plus references to outer sets and those
        variables -- so an instance only needs to copy the flattened ones
        that mention a variable."""
        nodes = [n for n in esets(sig) if n.level > self.level]
        evars = [n for n in nodes if n.kind == "var"]
        stop = {n.id for n in evars}
        for node in nodes:
            if node.kind == "acc":
                self._flatten(node, stop)
        enodes = [n for n in nodes if n.kind == "acc" and any(sub.id in stop for sub, _ex in n.subs)]
        return evars, enodes

    def _flatten(self, node, stop: set) -> None:
        names: set = set()
        terminals: dict = {}
        seen: dict = {}
        stack = [(node, EMPTY)]
        while stack:
            n, excluded = stack.pop()
            if n.id in seen:
                met = _meet_ex(seen[n.id], excluded)
                if met == seen[n.id]:
                    continue
                excluded = met
            seen[n.id] = excluded
            if n is not node and (n.level <= self.level or n.kind == "sealed" or n.id in stop):
                terminals[n.id] = (n, excluded)
                continue
            names |= _minus_ex(n.names, excluded)
            for sub, sub_excluded in n.subs:
                stack.append((sub, _union_ex(excluded, sub_excluded)))
        node.names = frozenset(names)
        node.subs = tuple(terminals.values())

    @staticmethod
    def _param_name(used: set) -> str:
        for name in _PARAM_NAMES:
            if name not in used:
                used.add(name)
                return name
        n = 1
        while f"T{n}" in used:
            n += 1
        used.add(f"T{n}")
        return f"T{n}"

    # -- declarations ------------------------------------------------------

    def _register_types(self, program: list) -> None:
        t = TParam("T")
        option = _TypeInfo("Option", [t])
        option.variants = {"none": {}, "some": {"value": t}}
        self.enums["Option"] = option
        t = TParam("T")
        promise = _TypeInfo("Promise", [t])
        # M25 (docs/ERRORS.md, docs/MAHC_FORMAT.md #4.1): `Promise` gains a
        # third variant, `Failed { error }`. The checker doesn't track
        # error types at all yet (M26 is the error-set checker) -- `error`
        # is Unknown/unchecked, exactly like every `RuntimeError` value is
        # never tracked.
        promise.variants = {"Pending": {}, "Settled": {"value": t}, "Failed": {"error": _unchecked()}}
        self.enums["Promise"] = promise

        # M25: the built-in `RuntimeError` enum -- pre-seeded here exactly
        # like `Option`/`Promise` above, since (unlike a user struct/enum)
        # it has no `EnumDecl` AST node for `_register_types`'s own walk,
        # below, to find. Every variant has one field, `message: String`
        # (see compiler/resolve.py's matching pre-seed of `enum_decls`).
        runtime_error = _TypeInfo("RuntimeError", [])
        runtime_error.variants = {
            name: {"message": STRING}
            for name in (
                "DivisionByZero",
                "TypeMismatch",
                "NoSuchField",
                "NoSuchMethod",
                "ArgumentError",
                "IndexOutOfRange",
                "MatchFailed",
                "InputError",
                "Internal",
            )
        }
        self.enums["RuntimeError"] = runtime_error

        decls = [n for n in _walk(program) if isinstance(n, (StructDecl, EnumDecl))]
        # Create every type first so field annotations can name any of them.
        for decl in decls:
            info = _TypeInfo(decl.name, [TParam(tp.name) for tp in decl.type_params])
            (self.structs if isinstance(decl, StructDecl) else self.enums)[decl.name] = info
        for decl in decls:
            if isinstance(decl, StructDecl):
                info = self.structs[decl.name]
                info.fields = self._field_types(
                    info, None, decl.fields, decl.field_types, decl.field_positions, decl.position
                )
            else:
                info = self.enums[decl.name]
                for index, (variant, names) in enumerate(decl.variants):
                    types = decl.variant_field_types[index] if index < len(decl.variant_field_types) else []
                    positions = (
                        decl.variant_field_positions[index] if index < len(decl.variant_field_positions) else []
                    )
                    info.variants[variant] = self._field_types(info, variant, names, types, positions, decl.position)

    def _field_types(self, info, variant, names, types, positions, decl_position) -> dict:
        system = self._in_prelude(decl_position)
        scope = {p.name: p for p in info.params}
        out = {}
        self.tparams.append(scope)
        try:
            for index, name in enumerate(names):
                annotation = types[index] if index < len(types) else None
                position = positions[index] if index < len(positions) else decl_position
                if annotation is not None:
                    out[name] = self._convert(annotation)
                elif system:
                    out[name] = TUnknown("explicit")
                else:
                    var = TVar(0)
                    out[name] = var
                    info.inferred.add((variant, name))
                    info.positions[(variant, name)] = position
                    owner = f"{info.name}.{variant}" if variant else info.name
                    self._record(position, f"field '{name}' of '{owner}'", var)
        finally:
            self.tparams.pop()
        return out

    def _register_globals(self, program: list) -> None:
        for stmt in program:
            if not isinstance(stmt, LetStmt):
                continue
            symbol = self._sym(self._name_pos(stmt))
            if symbol is None:
                continue
            if isinstance(stmt.value, FnExpr):
                self.items[symbol] = _Item(stmt)
            else:
                self.globals.add(symbol)
                self.env[symbol] = self._convert(stmt.type_ann) if stmt.type_ann is not None else TVar(0)

    # -- annotations -------------------------------------------------------

    def _convert(self, texpr):
        if isinstance(texpr, NullableType):
            return nullable(self._convert(texpr.inner))
        if isinstance(texpr, FnType):
            params = [self._convert(p) for p in texpr.params]
            ret = self._convert(texpr.ret) if texpr.ret is not None else NONE
            # M26: no `throws` clause means "inferred", like any other part
            # of a type left unwritten; one seals the function's error set.
            throws = self._sealed(texpr.throws, texpr.position) if texpr.throws is not None else None
            if throws is None:
                throws = ESet("var", self.level)
            return TFn(params, ret, throws=throws)
        if not isinstance(texpr, NamedType):
            return _unchecked()
        name = texpr.name
        args = [self._convert(a) for a in texpr.args]
        if name in PRIMITIVES:
            return PRIMITIVES[name]
        if name == "Unknown":
            return TUnknown("explicit")
        if name == "Self":
            return self.self_type if self.self_type is not None else _unchecked()
        for scope in reversed(self.tparams):
            if name in scope:
                return scope[name]
        if name in ("Vector", "Map"):
            return TCon(name, args)
        if name == "Type":
            # M41a (docs/REFLECTION.md): `Type<T>`, the type of the type
            # value `T` -- what a bare type name evaluates to.
            return TCon(name, args if len(args) == 1 else [self._fresh()])
        info = self.structs.get(name) or self.enums.get(name)
        if info is not None:
            if len(args) != len(info.params):
                args = info.fresh_args(self.level)
            if name == "Promise":
                # What its `.await` re-throws: inferred (M26).
                return TCon(name, args, ESet("var", self.level))
            return TCon(name, args)
        # A trait type (M23) or something the resolver already rejected.
        return _unchecked()

    # -- functions -----------------------------------------------------------

    def _check_item(self, item: _Item):
        if item.state == "done":
            return item.scheme
        if item.state == "busy":
            return Scheme((), item.mono)
        item.state = "busy"
        saved = (self.fn_stack, self.tparams, self.self_type)
        self.fn_stack, self.tparams, self.self_type = [], [], None
        stmt = item.stmt
        annotation = self._convert(stmt.type_ann) if stmt.type_ann is not None else None
        try:
            self._enter_level()

            def on_sig(sig):
                item.mono = annotation if annotation is not None else sig

            sig, declared = self._check_fn(stmt.value, annotation, on_sig=on_sig)
            annotated = prune(annotation) if annotation is not None else None
            annotated_throws = annotated.throws if isinstance(annotated, TFn) else None
            if (
                stmt.value.throws is None
                and (annotated_throws is None or annotated_throws.kind != "sealed")
                and self.r.is_user_export(stmt.name, self._name_pos(stmt))
            ):
                self.unannotated_exports.append((sig.throws, self._name_pos(stmt), stmt.name))
            if annotation is not None:
                self._expect(sig, annotation, stmt.value.position)
            self._exit_level()
            if annotation is not None:
                item.scheme = Scheme((), annotation)
            else:
                item.scheme = self._generalize(sig, declared)
            self._record_fn(stmt, item.scheme.type)
        finally:
            self.fn_stack, self.tparams, self.self_type = saved
            item.state = "done"
        return item.scheme

    def _record_fn(self, stmt: LetStmt, fn_type) -> None:
        fn_type = prune(fn_type)
        self.decl_types[self._name_pos(stmt)] = fn_type
        if isinstance(fn_type, TFn):
            self.decls.append((self._name_pos(stmt), f"the return type of '{stmt.name}'", fn_type.ret))

    def _check_fn(self, fn: FnExpr, expected=None, on_sig=None, self_type=None):
        strict, narrowed = self.u.strict_nullability, self.narrowed
        self.u.strict_nullability = self._strict_at(fn.position)
        self.narrowed = {}
        try:
            return self._check_fn_body(fn, expected, on_sig, self_type)
        finally:
            self.u.strict_nullability, self.narrowed = strict, narrowed

    def _check_fn_body(self, fn: FnExpr, expected, on_sig, self_type):
        """Check a function literal. Returns its signature and its own
        declared type parameters."""
        own = {tp.name: TParam(tp.name) for tp in fn.type_params}
        self.tparams.append(own)
        try:
            self._register_index_bounds(fn.type_params, own)
            exp = prune(expected) if expected is not None else None
            if not isinstance(exp, TFn):
                exp = None
            params = []
            for index, name in enumerate(fn.params):
                annotation = fn.param_types[index] if index < len(fn.param_types) else None
                if index == 0 and name == "self" and self_type is not None:
                    params.append(self_type)
                elif annotation is not None:
                    params.append(self._convert(annotation))
                elif index >= len(fn.params) - bin(fn.rest).count("1"):
                    # M41c: a rest parameter without an annotation holds
                    # `Vector<Unknown>` (`...`) / `Map<String, Unknown>` (`**`).
                    is_kw = fn.rest & 2 and index == len(fn.params) - 1
                    unknown = TUnknown("explicit")
                    params.append(TCon("Map", [STRING, unknown]) if is_kw else TCon("Vector", [unknown]))
                elif exp is not None and index < len(exp.params):
                    params.append(exp.params[index])
                else:
                    params.append(self._fresh())
            required = len(fn.params) - bin(fn.rest).count("1")
            for index, default in enumerate(fn.defaults):
                if default is not None:
                    required = index
                    break
            if fn.return_type is not None:
                ret = self._convert(fn.return_type)
            elif exp is not None:
                ret = exp.ret
            else:
                ret = self._fresh()
            # M26: the body's error set. A `throws` clause seals what
            # callers see; the body is checked against it at the end.
            acc = ESet("acc", self.level, position=fn.position)
            throws = acc
            sealed = self._sealed(fn.throws, fn.position) if fn.throws is not None else None
            if sealed is not None:
                throws = sealed
                whose = f"'{fn.name}'" if fn.name else "This function"
                self.throw_checks.append((acc, throws, fn.position, whose))
            sig = TFn(params, ret, required, fn.params, throws, fn.rest)
            if on_sig is not None:
                on_sig(sig)

            self.fn_stack.append(_FnCtx(ret, acc))
            try:
                for index, name in enumerate(fn.params):
                    position = fn.param_positions[index] if index < len(fn.param_positions) else fn.position
                    default = fn.defaults[index] if index < len(fn.defaults) else None
                    if default is not None:
                        self._expect(self._check_expr(default, params[index]), params[index], default.position)
                    what = "'self'" if name == "self" else f"parameter '{name}'"
                    self._declare(self._sym(position), params[index], position, what)
                body = self._check_block(fn.body, ret)
                tail = fn.body.tail
                self._expect(body, ret, tail.position if tail is not None else fn.position, "in the returned value")
            finally:
                self.fn_stack.pop()
            return sig, list(own.values())
        finally:
            self.tparams.pop()

    def _check_let_fn(self, stmt: LetStmt, symbol) -> None:
        """A nested `fn f` / `let f = fn ...`: generalized like a top-level
        one, but checked in place."""
        if stmt.type_ann is not None:
            annotation = self._convert(stmt.type_ann)
            self.env[symbol] = annotation
            sig, _ = self._check_fn(stmt.value, annotation)
            self._expect(sig, annotation, stmt.value.position)
            self.decl_types[self._name_pos(stmt)] = annotation
            return

        def on_sig(sig):
            self.env[symbol] = sig

        self._enter_level()
        sig, declared = self._check_fn(stmt.value, None, on_sig=on_sig)
        self._exit_level()
        scheme = self._generalize(sig, declared)
        self.env[symbol] = scheme
        self._record_fn(stmt, sig)

    # -- methods -------------------------------------------------------------

    def _register_index_bounds(self, declarations, scope) -> None:
        for decl in declarations:
            bounds = {
                bound.name: tuple(self._convert(arg) for arg in bound.args)
                for bound in decl.bounds
                if bound.name in ("Index", "IndexAssign") and len(bound.args) == 2
            }
            self.index_bounds[scope[decl.name]] = bounds

    def _impl_target(self, impl: ImplDecl):
        if impl.item_key is not None:
            return _unchecked()  # M41c: `self` is the function itself
        info = self.structs.get(impl.type_name) or self.enums.get(impl.type_name)
        if impl.type_args:
            return TCon(impl.type_name, [self._convert(a) for a in impl.type_args])
        if info is not None:
            return TCon(impl.type_name, [TParam(p.name) for p in info.params])
        if impl.type_name == "Vector":
            return TCon("Vector", [TParam("T")])
        if impl.type_name == "Map":
            return TCon("Map", [TParam("K"), TParam("V")])
        if impl.type_name in PRIMITIVES:
            return PRIMITIVES[impl.type_name]
        return _unchecked()

    def _register_methods(self, program: list) -> None:
        for decl in _walk(program):
            if isinstance(decl, AssignStmt) and isinstance(decl.target, Ident):
                symbol = self._sym(decl.target.position)
                self.assigned_symbols.add(symbol)
                if decl.target.address is not None and decl.target.address[0] > 0:
                    self.captured_writes.add(symbol)
            elif isinstance(decl, TraitDecl):
                scope = {tp.name: TParam(tp.name) for tp in decl.type_params}
                system = self._in_prelude(decl.position)
                table = self.trait_methods.setdefault(decl.name, {})
                for method in decl.methods:
                    table[method.name] = _Method(method, _unchecked(), scope, list(scope.values()), system)
            elif isinstance(decl, ImplDecl):
                scope = {tp.name: TParam(tp.name) for tp in decl.type_params}
                self.tparams = [scope]
                try:
                    target = self._impl_target(decl)
                    self._register_index_bounds(decl.type_params, scope)
                finally:
                    self.tparams = []
                params = list(scope.values())
                for p in free_params(target):
                    if p not in params:
                        params.append(p)
                system = self._in_prelude(decl.position)
                entry = self.impl_methods.setdefault(decl.item_key or decl.type_name, {"inherent": {}, "traits": {}})
                table = entry["inherent"] if decl.trait_name is None else entry["traits"].setdefault(decl.trait_name, {})
                for method in decl.methods:
                    table[method.name] = _Method(method, target, scope, params, system)

    def _methods_of(self, decl) -> list:
        if isinstance(decl, TraitDecl):
            table = self.trait_methods.get(decl.name, {})
        else:
            entry = self.impl_methods.get(decl.item_key or decl.type_name, {"inherent": {}, "traits": {}})
            table = entry["inherent"] if decl.trait_name is None else entry["traits"].get(decl.trait_name, {})
        return [table[m.name] for m in decl.methods if table.get(m.name) is not None and table[m.name].decl is m]

    def _method_scheme(self, m: _Method):
        """The method's generalized signature (receiver included), checking
        its body first if it hasn't been; None when it isn't typed (a
        prelude method without full annotations). M29: a fully annotated
        prelude method is taken at its word -- its written signature and
        `throws`, body unchecked -- so e.g. `to_number()` throws
        NumberParseError as far as the checker knows."""
        if m.state == "done":
            return m.scheme
        if m.state == "busy":
            return Scheme((), m.mono)
        if m.system and not self._fully_annotated(m.decl):
            m.state = "done"
            return None
        m.state = "busy"
        saved = (self.fn_stack, self.tparams, self.self_type)
        self.fn_stack, self.tparams, self.self_type = [], [m.scope], m.target
        try:
            decl = m.decl
            if decl.fn is None or m.system:
                # A required trait method (or an annotated prelude one):
                # its written signature only.
                own = {tp.name: TParam(tp.name) for tp in decl.type_params}
                self.tparams.append(own)
                params = []
                for index, name in enumerate(decl.params):
                    annotation = decl.param_types[index] if index < len(decl.param_types) else None
                    if index == 0 and name == "self":
                        params.append(m.target)
                    else:
                        params.append(self._convert(annotation) if annotation is not None else _unchecked())
                ret = self._convert(decl.return_type) if decl.return_type is not None else _unchecked()
                required = next(
                    (i for i, d in enumerate(decl.defaults) if d is not None), len(decl.params) - bin(decl.rest).count("1")
                )
                throws = self._sealed(decl.throws, decl.position) if decl.throws is not None else None
                m.scheme = Scheme(list(own.values()) + m.params, TFn(params, ret, required, decl.params, throws, decl.rest))
                return m.scheme
            self._enter_level()

            def on_sig(sig):
                m.mono = sig

            sig, declared = self._check_fn(decl.fn, None, on_sig=on_sig, self_type=m.target)
            self._exit_level()
            m.scheme = self._generalize(sig, declared + m.params)
            if decl.fn.name_position is not None:
                self.decl_types[decl.fn.name_position] = sig
            return m.scheme
        finally:
            self.fn_stack, self.tparams, self.self_type = saved
            m.state = "done"

    @staticmethod
    def _fully_annotated(decl) -> bool:
        """Every parameter but `self`, and the return type, written."""
        if decl.return_type is None:
            return False
        for index, name in enumerate(decl.params):
            if index == 0 and name == "self":
                continue
            if index >= len(decl.param_types) or decl.param_types[index] is None:
                return False
        return True

    def _find_method(self, type_name: str, name: str, trait: str | None = None):
        """The `_Method` `Type.name` dispatches to: the inherent impl first,
        then the one trait impl (or its trait's default) providing it."""
        entry = self.impl_methods.get(type_name)
        if entry is None:
            return None
        if trait is not None:
            methods = entry["traits"].get(trait)
            if methods is None:
                return None
            return methods.get(name) or self.trait_methods.get(trait, {}).get(name)
        if name in entry["inherent"]:
            return entry["inherent"][name]
        hits = []
        for trait, fns in entry["traits"].items():
            if name in fns:
                hits.append(fns[name])
            elif name in self.trait_methods.get(trait, {}):
                hits.append(self.trait_methods[trait][name])
        return hits[0] if len(hits) == 1 else None

    def _native_method(self, receiver, name: str):
        """The signature (receiver included) of a built-in type's native
        method, or None."""
        if not isinstance(receiver, TCon):
            return None
        if name == "to_string":
            return TFn([receiver], STRING, 1, ["self"])
        # (extra parameters, return type, how many extras are required)
        optional: dict = {"copy": 0}
        if receiver.name == "String":
            strings = TCon("Vector", [STRING])
            # M29: docs/STDLIB.md's String methods.
            table = {
                "len": ([], NUMBER),
                "char_at": ([("i", NUMBER)], STRING),
                "split": ([("sep", STRING), ("limit", NUMBER)], strings),
                "trim": ([], STRING),
                "trim_start": ([], STRING),
                "trim_end": ([], STRING),
                "pad_start": ([("width", NUMBER), ("fill", STRING)], STRING),
                "pad_end": ([("width", NUMBER), ("fill", STRING)], STRING),
                "replace": ([("from", STRING), ("to", STRING)], STRING),
                "replace_all": ([("from", STRING), ("to", STRING)], STRING),
                "starts_with": ([("prefix", STRING)], BOOL),
                "ends_with": ([("suffix", STRING)], BOOL),
                "contains": ([("part", STRING)], BOOL),
                "index_of": ([("part", STRING)], TCon("Option", [NUMBER])),
                "repeat": ([("count", NUMBER)], STRING),
                "to_upper": ([], STRING),
                "to_lower": ([], STRING),
                "lines": ([], strings),
                "parse_number": ([], NUMBER),
                "to_bytes": ([], BYTES),  # M37
            }
            optional = {"split": 0, "pad_start": 1, "pad_end": 1}
        elif receiver.name == "Bytes":
            # M37: docs/STDLIB.md's Bytes methods.
            table = {
                "len": ([], NUMBER),
                "push": ([("value", NUMBER)], NONE),
                "pop": ([], nullable(NUMBER) if self.u.strict_nullability else NUMBER),
                "extend": ([("other", BYTES)], NONE),
                "copy": ([], BYTES),
                "to_vector": ([], TCon("Vector", [NUMBER])),
                "to_text": ([], TCon("Option", [STRING])),
                "to_text_lossy": ([], STRING),
                "to_hex": ([], STRING),
                "to_base64": ([], STRING),
                "index_of": ([("needle", BYTES)], TCon("Option", [NUMBER])),
            }
        elif receiver.name == "Vector" and len(receiver.args) == 1:
            (t,) = receiver.args
            table = {
                "len": ([], NUMBER),
                "push": ([("value", t)], NONE),
                "pop": ([], nullable(t) if self.u.strict_nullability else t),
                "push_start": ([("value", t)], NONE),
                "pop_start": ([], nullable(t) if self.u.strict_nullability else t),
                "copy": ([("deep", BOOL)], receiver),
                "join": ([("sep", STRING)], STRING),  # M29
            }
            optional = {"copy": 0, "join": 0}
        elif receiver.name == "Map" and len(receiver.args) == 2:
            k, v = receiver.args
            table = {
                "len": ([], NUMBER),
                "keys": ([], TCon("Vector", [k])),
                "values": ([], TCon("Vector", [v])),
                "has": ([("key", k)], BOOL),
                "remove": ([("key", k)], nullable(v) if self.u.strict_nullability else v),
                "copy": ([("deep", BOOL)], receiver),
            }
        else:
            return None
        if name not in table:
            return None
        extra, ret = table[name]
        required = 1 + optional.get(name, len(extra))
        return TFn([receiver] + [t for _n, t in extra], ret, required, ["self"] + [n for n, _t in extra])

    def _instance(self, type_name: str):
        """A fresh instance of a named type (for binding an unknown
        receiver), or None."""
        info = self.structs.get(type_name) or self.enums.get(type_name)
        if info is not None:
            return TCon(type_name, info.fresh_args(self.level))
        if type_name in ("String", "Number", "Bool", "Bytes"):
            return PRIMITIVES[type_name]
        if type_name == "Vector":
            return TCon("Vector", [self._fresh()])
        if type_name == "Map":
            return TCon("Map", [self._fresh(), self._fresh()])
        return None

    def _method_sig(self, receiver, name: str, trait: str | None = None):
        """The instantiated signature (receiver included) of `receiver.name`,
        or None."""
        receiver = prune(receiver)
        if isinstance(receiver, TCon):
            m = self._find_method(receiver.name, name, trait)
            if m is not None:
                scheme = self._method_scheme(m)
                return instantiate(scheme, self.level) if scheme is not None else _unchecked()
            return self._native_method(receiver, name) if trait is None else None
        if isinstance(receiver, TFn) and receiver.item is not None:
            # M41c: a top-level function's item type -- the methods of the
            # impls written for that function.
            m = self._find_method(receiver.item, name, trait)
            if m is not None:
                scheme = self._method_scheme(m)
                return instantiate(scheme, self.level) if scheme is not None else _unchecked()
        return None

    def _infer_receiver(self, var, name: str) -> None:
        """An unbound receiver becomes the one type that has a method
        `name` (docs/TYPES.md's "Inferring a parameter from its uses")."""
        found = set()
        for type_name, entry in self.impl_methods.items():
            if type_name.startswith("fn#"):
                continue  # a function's item type isn't a type a variable can be
            if self._find_method(type_name, name) is not None:
                found.add(type_name)
        for type_name, sample in (("String", STRING), ("Vector", TCon("Vector", [NONE])), ("Map", TCon("Map", [NONE, NONE]))):
            if name != "to_string" and self._native_method(sample, name) is not None:
                found.add(type_name)
        # M37: Bytes shares `push`/`pop`/`len`/`index_of`... with older types;
        # it's inferred only from a method nothing else has (`to_hex`), so
        # `v.push(x)` still means a Vector.
        if not found and name != "to_string" and self._native_method(BYTES, name) is not None:
            found.add("Bytes")
        if len(found) != 1:
            return
        instance = self._instance(found.pop())
        if instance is not None:
            self._try_unify(var, instance)

    @staticmethod
    def _has_spread(args, kwargs) -> bool:
        return any(isinstance(a, SpreadArg) for a in args) or any(name is None for name, _v, _p in kwargs)

    def _check_args_only(self, args, kwargs) -> None:
        for arg in args:
            self._escape(self._check_expr(arg), arg.position)
        for _name, value, _position in kwargs:
            self._escape(self._check_expr(value), value.position)

    def _escape(self, actual, position: int, error_sink=None) -> None:
        """M26: a function value passed where the checker can't follow it
        (an `Unknown` parameter, an unchecked prelude method) counts as
        throwing its errors right there."""
        actual = prune(actual)
        if isinstance(actual, TFn) and actual.throws is not None:
            if error_sink is None:
                self._raise(actual.throws, position)
            else:
                self.u.flow(actual.throws, error_sink, EMPTY)
                self.u.commit()

    def _bind_method(self, sig, receiver, receiver_position):
        """Check the receiver and return the method's callable signature."""
        sig = prune(sig)
        if not isinstance(sig, TFn) or not sig.params:
            return sig if isinstance(sig, TUnknown) else _unchecked()
        self._expect(receiver, sig.params[0], receiver_position, "in the receiver")
        names = sig.names[1:] if sig.names is not None else None
        return TFn(sig.params[1:], sig.ret, max(sig.required - 1, 0), names, sig.throws, sig.rest)

    def _call_bound(self, sig, receiver, receiver_position, args, kwargs, position):
        bound = self._bind_method(sig, receiver, receiver_position)
        if isinstance(bound, TUnknown):
            self._check_args_only(args, kwargs)
            return bound
        return self._apply(bound, args, kwargs, position)

    def _check_method_call(self, expr: MethodCall):
        obj = expr.obj
        if isinstance(obj, Ident) and self._sym(obj.position) is None:
            return self._check_path_call(expr)
        receiver = prune(self._check_expr(obj))
        if is_con(receiver, "?"):
            self._error(expr.position, f"Check {show(receiver)} for none before calling '{expr.method}'")
            self._check_args_only(expr.args, expr.kwargs)
            return _recovery()
        if not self._require_specific(receiver, expr.position, f"calling '{expr.method}'"):
            self._check_args_only(expr.args, expr.kwargs)
            self._raise_names({UNKNOWN_ERROR}, expr.position)
            return _recovery()
        if isinstance(receiver, TVar):
            self._infer_receiver(receiver, expr.method)
            receiver = prune(receiver)
        sig = self._method_sig(receiver, expr.method)
        if sig is None and self.u.strict_nullability and is_con(receiver, "None"):
            # `none` is the unit variant of Option and supports its methods.
            sig = self._method_sig(TCon("Option", [self._fresh()]), expr.method)
        if sig is None and isinstance(receiver, TCon) and receiver.name in self.structs:
            if expr.method in self.structs[receiver.name].fields:
                # A closure stored in a field: `p.f()`.
                field = self._field_type(receiver, expr.method, expr.position)[0]
                self.field_types[expr.position] = (receiver, field)
                return self._apply_callee(prune(field), expr.args, expr.kwargs, expr.position)
        if sig is None:
            if self.u.strict_nullability and is_con(receiver, "None"):
                self._error(expr.position, f"None has no method '{expr.method}'")
                self._check_args_only(expr.args, expr.kwargs)
                return _recovery()
            if isinstance(receiver, TUnknown) and receiver.kind != "unchecked":
                if receiver.kind != "recovery":
                    self._raise_unknown(expr.position)
                self._check_args_only(expr.args, expr.kwargs)
                return receiver
            self._check_args_only(expr.args, expr.kwargs)
            return self._unsupported(expr.position, f"Cannot resolve method '{expr.method}' for {show(receiver)}")
        self.method_types[expr.position] = sig
        return self._call_bound(sig, receiver, obj.position, expr.args, expr.kwargs, expr.position)

    def _check_path_call(self, expr: MethodCall):
        """`Type.f(args)` / `Trait.m(recv, args)`."""
        name = expr.obj.name
        if name == "Self" and isinstance(prune(self.self_type), TCon):
            name = prune(self.self_type).name
        if expr.trait_name in ("Index", "IndexAssign"):
            return self._check_index_path_call(expr)
        if name in self.trait_methods and name not in self.impl_methods and expr.args:
            receiver_expr, arguments = expr.dynamic_operands()
            receiver = prune(self._check_expr(receiver_expr))
            sig = None
            if isinstance(receiver, TCon):
                sig = self._method_sig(receiver, expr.method)
            if sig is None and expr.method in self.trait_methods[name]:
                scheme = self._method_scheme(self.trait_methods[name][expr.method])
                sig = instantiate(scheme, self.level) if scheme is not None else None
            if sig is None:
                self._check_args_only(arguments, expr.kwargs)
                return self._unsupported(expr.position, f"Cannot resolve '{name}.{expr.method}' for {show(receiver)}")
            self.method_types[expr.position] = sig
            return self._call_bound(sig, receiver, receiver_expr.position, arguments, expr.kwargs, expr.position)
        m = self._find_method(name, expr.method)
        sig = None
        if m is not None:
            scheme = self._method_scheme(m)
            sig = instantiate(scheme, self.level) if scheme is not None else None
        else:
            instance = self._instance(name)
            if instance is not None:
                sig = self._native_method(instance, expr.method)
        if sig is None:
            self._check_args_only(expr.args, expr.kwargs)
            return self._unsupported(expr.position, f"Cannot resolve '{name}.{expr.method}'")
        self.method_types[expr.position] = sig
        return self._apply_callee(prune(sig), expr.args, expr.kwargs, expr.position)

    # -- statements ------------------------------------------------------

    def _check_block(self, block: Block, hint=None):
        diverges = False
        for stmt in block.stmts:
            if self._check_stmt(stmt):
                diverges = True
        result = self._check_expr(block.tail, hint) if block.tail is not None else NONE
        if self.narrowed and opens_defer_scope(block.stmts):
            self._invalidate_captured()
        return NEVER if diverges else result

    def _check_stmt(self, stmt) -> bool:
        """Check a statement; True if it never finishes normally."""
        if isinstance(stmt, LetStmt):
            return self._check_let(stmt)
        if isinstance(stmt, AssignStmt):
            self._check_assign(stmt)
            return False
        if isinstance(stmt, ExprStmt):
            return is_con(prune(self._check_expr(stmt.value, used=False)), "Never")
        if isinstance(stmt, PrintStmt):
            for arg in stmt.args:
                self._check_expr(arg)
            for name, value in stmt.options:
                if name == "flush":
                    self._expect(self._check_expr(value, BOOL), BOOL, value.position, "for print's flush option")
                else:
                    self._check_expr(value)
            self._invalidate_captured()
            return False
        if isinstance(stmt, (IfStmt, MatchStmt, WhileStmt, ForStmt, Block)):
            return is_con(prune(self._check_expr(stmt, used=False)), "Never")
        if isinstance(stmt, ReturnStmt):
            ctx = self.fn_stack[-1] if self.fn_stack else None
            hint = ctx.ret if ctx is not None else None
            value = self._check_expr(stmt.value, hint) if stmt.value is not None else NONE
            if ctx is not None:
                self._expect(value, ctx.ret, stmt.position, "in the returned value")
            return True
        if isinstance(stmt, BreakStmt):
            loops = self._loops()
            loop = loops[-1] if loops else None
            value = self._check_expr(stmt.value) if stmt.value is not None else NONE
            if loop is not None:
                loop.broke = True
                self._expect(value, loop.var, stmt.position, "in the loop's break value")
            return True
        if isinstance(stmt, ContinueStmt):
            return True
        if isinstance(stmt, TestDecl):
            # M28: a test body is checked like any function; the runner
            # catches whatever it throws, so its errors go nowhere.
            self._check_fn(stmt.fn)
            return False
        if isinstance(stmt, DeferStmt):
            # M26: a deferred block runs as this scope exits, so its
            # errors are this scope's.
            closure = prune(self._check_expr(stmt.closure_expr))
            if isinstance(closure, TFn):
                self._raise(closure.throws, stmt.position)
            return False
        if isinstance(stmt, (StructDecl, EnumDecl, TraitDecl, ImplDecl)):
            return False
        self._check_expr(stmt)
        return False

    def _check_let(self, stmt: LetStmt) -> bool:
        position = self._name_pos(stmt)
        symbol = self._sym(position)
        if isinstance(stmt.value, FnExpr):
            self._check_let_fn(stmt, symbol)
            return False
        what = f"'{stmt.name}'"
        if symbol in self.globals:
            # A top-level `let`, registered up front (see `_register_globals`).
            declared = self.env[symbol]
            if stmt.deferred:
                self._record(position, what, declared)
                return False
            value = self._check_expr(stmt.value, declared)
            self._expect(value, declared, stmt.value.position)
            self._record(position, what, declared)
            return is_con(prune(value), "Never")
        if stmt.type_ann is not None:
            declared = self._convert(stmt.type_ann)
            value = self._check_expr(stmt.value, declared)
            self._expect(value, declared, stmt.value.position)
            self._declare(symbol, declared, position, what)
            return is_con(prune(value), "Never")
        value = self._check_expr(stmt.value)
        pruned = prune(value)
        if (is_con(pruned, "None") and not self.u.strict_nullability) or is_con(pruned, "Never"):
            # `let x = none` leaves the type open: the first non-none value
            # assigned later decides it.
            var = self._fresh()
            if is_con(pruned, "None"):
                self._note_none(var)
            value = var
        self._declare(symbol, value, position, what)
        return is_con(pruned, "Never")

    def _check_assign(self, stmt: AssignStmt) -> None:
        target = stmt.target
        if isinstance(target, Ident):
            expected = self._ident_type(target)
            value = self._check_expr(stmt.value, expected)
            self._expect(value, expected, stmt.value.position, f"assigning to '{target.name}'")
            self.narrowed.pop(self._sym(target.position), None)
        elif isinstance(target, FieldAccess):
            if self.u.strict_nullability or self.narrowed:
                # The RHS can invalidate a refinement before the receiver loads.
                value = self._check_expr(stmt.value)
                obj = self._check_expr(target.obj)
                field_type, info, key = self._field_type(obj, target.field, target.position)
            else:
                obj = self._check_expr(target.obj)
                field_type, info, key = self._field_type(obj, target.field, target.position)
                value = self._check_expr(stmt.value, field_type)
            self._expect_field(value, field_type, info, key, stmt.value.position)
            self._invalidate_captured()
        elif isinstance(target, Index):
            self._check_index(index_write(target, stmt.value))
            self._invalidate_captured()
        else:
            self._check_expr(target)
            self._check_expr(stmt.value)

    # -- expressions -----------------------------------------------------

    def _check_expr(self, expr, hint=None, used: bool = True):
        result = self._check_expr_type(expr, hint, used)
        if self.narrowed and (
            isinstance(expr, (Call, MethodCall, Index, DetachExpr, SleepAsyncExpr, StructLit, NativeCall))
            or isinstance(expr, FieldAccess) and expr.field == "await"
            or isinstance(expr, Binary) and expr.op == "+"
        ):
            self._invalidate_captured()
        return result

    def _check_expr_type(self, expr, hint, used: bool):
        if isinstance(expr, NumberLit):
            return NUMBER
        if isinstance(expr, StringLit):
            return STRING
        if isinstance(expr, BoolLit):
            return BOOL
        if isinstance(expr, Ident):
            if expr.type_value is not None:
                return self._type_value_type(expr.type_value)
            symbol = self._sym(expr.position)
            return self.narrowed[symbol] if symbol in self.narrowed else self._ident_type(expr)
        if isinstance(expr, SpreadArg):
            # M41a: `...xs` / `**m` -- checked as the expression it wraps;
            # what it expands to isn't tracked.
            self._check_expr(expr.value)
            return _unchecked()
        if isinstance(expr, Unary):
            operand = self._check_expr(expr.operand)
            if expr.op == "-":
                self._expect(operand, NUMBER, expr.operand.position, "in the negated value")
                return NUMBER
            return BOOL
        if isinstance(expr, Binary):
            return self._check_binary(expr)
        if isinstance(expr, Call):
            result = self._check_call(expr)
            return result
        if isinstance(expr, SleepAsyncExpr):
            self._expect(self._check_expr(expr.arg), NUMBER, expr.arg.position)
            return NONE
        if isinstance(expr, DetachExpr):
            if expr.thread is not None:
                # M44: `detach(t) expr` needs std:thread's Thread.
                thread = prune(self._check_expr(expr.thread))
                if self._known(thread) and not self._is_std_thread_type(thread, "Thread"):
                    self._error(expr.position, f"detach(...) needs a thread.Thread, got {show(thread)}")
            # M26: the task's errors fail its Promise instead of happening
            # here; `.await` re-throws them.
            node = ESet("acc", self.level, position=expr.position)
            accs = self._accs()
            accs.append(node)
            try:
                inner = self._check_expr(expr.call)
            finally:
                accs.pop()
            if expr.thread is None and isinstance(expr.paren_head, Ident):
                head = prune(self._ident_type(expr.paren_head))
                if self._is_std_thread_type(head, "Thread"):
                    self._warn(
                        expr.position,
                        "'detach (...)' here is not the thread form, so nothing runs on the thread; put the "
                        "operand on the same line as 'detach(t)', or write 'detach(t) { ... }'",
                    )
            return TCon("Promise", [inner], node)
        if isinstance(expr, AtomicExpr):
            # M45: the body is checked inline, as a plain block (never as a
            # lambda: it declares nothing and its throws are the caller's).
            return self._check_block(expr.closure.body, hint)
        if isinstance(expr, RetryExpr):
            return NEVER
        if isinstance(expr, FnExpr):
            sig, _ = self._check_fn(expr, hint)
            return sig
        if isinstance(expr, StructLit):
            return self._check_struct_lit(expr)
        if isinstance(expr, EnumLit):
            return self._check_enum_lit(expr)
        if isinstance(expr, FieldAccess):
            return self._check_field_access(expr)
        if isinstance(expr, MethodCall):
            result = self._check_method_call(expr)
            return result
        if isinstance(expr, IfStmt):
            return self._check_if(expr, hint, used)
        if isinstance(expr, MatchStmt):
            return self._check_match(expr, hint, used)
        if isinstance(expr, WhileStmt):
            return self._check_while(expr, used)
        if isinstance(expr, ForStmt):
            return self._check_for(expr, used)
        if isinstance(expr, Block):
            return self._check_block(expr, hint)
        if isinstance(expr, VectorLit):
            hinted = prune(hint) if hint is not None else None
            element_hint = hinted.args[0] if is_con(hinted, "Vector") else None
            if self.u.strict_nullability and element_hint is None and expr.items:
                elements = [(self._check_expr(item), item.position) for item in expr.items]
                return TCon("Vector", [self._infer_collection_values(elements, "in a Vector element")])
            element = element_hint if element_hint is not None else self._fresh()
            for item in expr.items:
                self._expect(self._check_expr(item, element_hint), element, item.position, "in a Vector element")
            return TCon("Vector", [element])
        if isinstance(expr, MapLit):
            hinted = prune(hint) if hint is not None else None
            if is_con(hinted, "Map"):
                key, value = hinted.args
            else:
                key, value = self._fresh(), self._fresh()
            values = []
            for k, v in expr.pairs:
                self._expect(self._check_expr(k), key, k.position, "in a Map key")
                actual = self._check_expr(v, value)
                if self.u.strict_nullability and not is_con(hinted, "Map"):
                    values.append((actual, v.position))
                else:
                    self._expect(actual, value, v.position, "in a Map value")
            if values:
                value = self._infer_collection_values(values, "in a Map value")
            return TCon("Map", [key, value])
        if isinstance(expr, Index):
            return self._check_index(index_read(expr))
        if isinstance(expr, NativeCall):
            # M27: an `extern fn`'s body; the declaration's annotations are
            # the native's type, so the call itself is unchecked.
            for arg in expr.args:
                self._check_expr(arg)
            return TUnknown("explicit")
        if isinstance(expr, ThrowExpr):
            # M25 (docs/ERRORS.md): `throw e` never produces a value.
            self._check_throw(expr)
            return NEVER
        if isinstance(expr, TryExpr):
            return self._check_try(expr, hint, used)
        if isinstance(expr, ErrorNode):
            return _recovery()
        return _unchecked()

    def _infer_collection_values(self, values, context):
        types = [prune(t) for t, _ in values]
        if all(is_con(t, "None") for t in types):
            return NONE
        element = self._fresh()
        if any(is_con(t, "None") or is_con(t, "?") for t in types):
            element = nullable(element)
        for actual, position in values:
            self._expect(actual, element, position, context)
        return element

    def _type_value_type(self, type_value):
        """M41a: a bare type name is a value of type `Type<T>`; a generic
        type gets fresh inference variables for its arguments (`Type<Pair<?,
        ?>>`)."""
        kind, name = type_value
        if kind == "prim":
            if name in PRIMITIVES:
                inner = PRIMITIVES[name]
            elif name == "Vector":
                inner = TCon("Vector", [self._fresh()])
            elif name == "Map":
                inner = TCon("Map", [self._fresh(), self._fresh()])
            elif name == "Type":
                inner = TCon("Type", [self._fresh()])
            else:
                inner = _unchecked()  # Function
        else:
            inner = self._convert(NamedType(name=name, args=[], position=0))
        return TCon("Type", [inner])

    def _ident_type(self, ident: Ident):
        symbol = self._sym(ident.position)
        if symbol is None:
            return _unchecked()
        item = self.items.get(symbol)
        if item is not None:
            fn_type = instantiate(self._check_item(item), self.level)
            if item.stmt.is_decl and isinstance(prune(fn_type), TFn):
                # M41c: the item type of a top-level function: this function
                # type, which also finds `impl somefn`'s methods
                t = prune(fn_type)
                return TFn(t.params, t.ret, t.required, t.names, t.throws, t.rest, f"fn#{item.stmt.name}")
            return fn_type
        t = self.env.get(symbol)
        if t is None:
            return _unchecked()
        if isinstance(t, Scheme):
            return instantiate(t, self.level)
        return t

    def _check_binary(self, expr: Binary):
        op, short_value = expr.dispatch()
        if short_value is not None:
            self.narrowed = self._common_refinements(self._condition_paths(expr))
            return BOOL
        lhs = self._check_expr(expr.lhs)
        rhs = self._check_expr(expr.rhs)
        if op in ("and", "or", "eq", "neq"):
            return BOOL
        if op in _ARITH_OPS:
            self._expect(lhs, NUMBER, expr.lhs.position, f"in the left operand of '{op}'")
            self._expect(rhs, NUMBER, expr.rhs.position, f"in the right operand of '{op}'")
            return NUMBER
        if op != "+" or not (is_con(prune(lhs), "String") or is_con(prune(rhs), "String")):
            left = self._require_specific(lhs, expr.lhs.position, "using it as an operand")
            right = self._require_specific(rhs, expr.rhs.position, "using it as an operand")
            if not (left and right):
                return _recovery()
        return self._binop(op, lhs, rhs, expr.position)

    def _check_call(self, expr: Call):
        if expr.builtin == "input":
            # M33: `input(prompt = "") -> String throws EndOfInput`.
            for arg in expr.args:
                self._expect(self._check_expr(arg), STRING, arg.position, "in the prompt")
            self._raise_names({"EndOfInput"}, expr.position)
            return STRING
        if expr.builtin is not None:
            # M27: the built-in `sin`/`cos` (see resolve.py).
            self._expect(self._check_expr(expr.args[0]), NUMBER, expr.args[0].position)
            return NUMBER
        callee = prune(self._check_expr(expr.callee))
        return self._apply_callee(callee, expr.args, expr.kwargs, expr.position)

    def _apply_callee(self, callee, args, kwargs, position: int):
        """Call a value of type `callee` (already pruned)."""
        if isinstance(callee, TVar):
            fn = TFn([self._fresh() for _ in args], self._fresh(), throws=ESet("var", self.level))
            self._try_unify(callee, fn)
            callee = fn
        if isinstance(callee, TUnknown) or not isinstance(callee, TFn):
            if not isinstance(callee, TUnknown):
                self._error(position, f"{show(callee)} is not a function")
                callee = _recovery()
            elif not self._require_specific(callee, position, "calling it"):
                self._raise_names({UNKNOWN_ERROR}, position)
                callee = _recovery()
            elif callee.kind not in ("unchecked", "recovery"):
                self._raise_unknown(position)
            self._check_args_only(args, kwargs)
            return callee
        return self._apply(callee, args, kwargs, position)

    @staticmethod
    def _collection_item(t, name: str, which: int):
        """M41c: the element type of a rest parameter's collection type
        (`Vector<T>` -> T, `Map<String, T>` -> T), or None when it isn't one
        (nothing is then checked against it)."""
        t = prune(t)
        if isinstance(t, TCon) and t.name == name and len(t.args) > which:
            return t.args[which]
        return None

    def _positional_parameters(self, callee: TFn, count: int):
        fixed = len(callee.params) - bin(callee.rest).count("1")
        rest = self._collection_item(callee.params[fixed], "Vector", 0) if callee.rest & 1 else None
        params = [callee.params[i] if i < fixed else rest for i in range(count)]
        return fixed, params

    def _apply(self, callee: TFn, args, kwargs, position: int):
        """Match arguments to a function type's parameters by position and
        keyword, check each, and give the return type."""
        if self._has_spread(args, kwargs):
            # M41a: `f(...xs, **m)` -- how many arguments and which keywords
            # there are is only known at run time, so nothing is matched to
            # parameters; the call's own errors still count.
            self._check_args_only(args, kwargs)
            self._raise(callee.throws, position)
            self._unsupported(position, "Cannot verify arguments expanded by a spread")
            return callee.ret
        params = callee.params
        # M41c: the last parameter(s) may be rest parameters: they take the
        # extra positional / unmatched keyword arguments.
        n_ord, positional = self._positional_parameters(callee, len(args))
        kw_item = self._collection_item(params[-1], "Map", 1) if callee.rest & 2 else None
        pairs = list(zip(args, positional))
        filled = set(range(min(n_ord, len(args))))
        if len(args) > n_ord and not callee.rest & 1:
            self._error(
                position,
                f"Too many arguments: expected at most {n_ord}, found {len(args)}",
            )
        for name, value, kw_position in kwargs:
            if callee.names is None:
                pairs.append((value, None))
                continue
            if name not in callee.names[:n_ord]:
                if callee.rest & 2:
                    pairs.append((value, kw_item))
                    continue
                self._error(kw_position, f"No parameter named '{name}'")
                pairs.append((value, None))
                continue
            index = callee.names.index(name)
            if index in filled:
                self._error(kw_position, f"Argument '{name}' is given twice")
            filled.add(index)
            pairs.append((value, params[index]))
        missing = [i for i in range(callee.required) if i not in filled]
        if missing:
            if callee.names is not None:
                names = ", ".join(f"'{callee.names[i]}'" for i in missing)
                self._error(position, f"Missing argument {names}")
            else:
                self._error(
                    position,
                    f"Too few arguments: expected {callee.required}, found {len(filled)}",
                )
        # Closures last, so the other arguments bind type variables first.
        ordered = [p for p in pairs if not isinstance(p[0], FnExpr)] + [p for p in pairs if isinstance(p[0], FnExpr)]
        for arg, param in ordered:
            actual = self._check_expr(arg, param)
            self._check_argument(actual, param, arg.position)
        self._raise(callee.throws, position)
        return callee.ret

    def _check_argument(self, actual, param, position, context="in an argument", *, error_sink=None) -> None:
        if param is not None:
            self._expect(actual, param, position, context)
        if param is None or isinstance(prune(param), TUnknown):
            self._escape(actual, position, error_sink)

    # -- structs and enums -------------------------------------------------

    def _expect_field(self, value, field_type, info, key, position) -> None:
        """Assign to a field. An unannotated field's type is inferred from
        every site; when two sites disagree it becomes Unknown, with an
        error at the second one."""
        if info is not None and key in info.inferred:
            if self._try_assign(value, field_type):
                return
            variant, name = key
            owner = f"{info.name}.{variant}" if variant else info.name
            self._error(
                position,
                f"Field '{name}' of '{owner}' was inferred as {show(field_type)} elsewhere, "
                f"but is given {show(value)} here; annotate the field",
            )
            fields = info.variants[variant] if variant else info.fields
            what = f"field '{name}' of '{owner}'"
            fields[name] = TUnknown("implicit", position, what)
            self.decls.append((info.positions[key], what, fields[name]))
            info.inferred.discard(key)
            return
        self._expect(value, field_type, position)

    def _check_struct_lit(self, expr: StructLit):
        info = self.structs.get(expr.type_name)
        if info is None:
            for _name, value in expr.fields:
                self._check_expr(value)
            return _unchecked()
        args = info.fresh_args(self.level)
        mapping = dict(zip(info.params, args))
        for name, value in expr.fields:
            field_type = subst(info.fields.get(name, _unchecked()), mapping)
            actual = self._check_expr(value, field_type)
            self._expect_field(actual, field_type, info, (None, name), value.position)
        return TCon(expr.type_name, args)

    def _check_enum_lit(self, expr: EnumLit):
        if expr.type_name == "Option" and expr.variant == "none":
            return NONE
        info = self.enums.get(expr.type_name)
        fields = info.variants.get(expr.variant) if info is not None else None
        if fields is None:
            for _name, value in expr.fields:
                self._check_expr(value)
            return _unchecked()
        args = info.fresh_args(self.level)
        mapping = dict(zip(info.params, args))
        for name, value in expr.fields:
            field_type = subst(fields.get(name, _unchecked()), mapping)
            actual = self._check_expr(value, field_type)
            self._expect_field(actual, field_type, info, (expr.variant, name), value.position)
        return TCon(expr.type_name, args)

    def _unique_type_with_field(self, field: str):
        """The one struct, or enum with exactly one variant, that has a
        field named `field` -- None when there isn't exactly one."""
        found = [info for info in self.structs.values() if field in info.fields]
        for info in self.enums.values():
            having = [v for v, fields in info.variants.items() if field in fields]
            if having:
                found.append(info if len(having) == 1 else None)
        return found[0] if len(found) == 1 else None

    def _field_type(self, obj, field: str, position: int):
        """(field type, _TypeInfo or None, key) of `obj.field`, reporting
        a missing field."""
        obj = prune(obj)
        if isinstance(obj, TVar):
            info = self._unique_type_with_field(field)
            if info is None:
                return TUnknown("implicit", position, f"'.{field}'"), None, None
            self._try_unify(obj, TCon(info.name, info.fresh_args(self.level)))
            obj = prune(obj)
        if isinstance(obj, TUnknown):
            field_type = obj if self._require_specific(obj, position, f"accessing '{field}'") else _recovery()
            return field_type, None, None
        if isinstance(obj, TCon):
            info = self.structs.get(obj.name)
            if info is not None:
                if field not in info.fields:
                    self._error(position, f"'{obj.name}' has no field '{field}'")
                    return _recovery(), None, None
                mapping = dict(zip(info.params, obj.args))
                return subst(info.fields[field], mapping), info, (None, field)
            info = self.enums.get(obj.name)
            if info is not None:
                having = [v for v, fields in info.variants.items() if field in fields]
                if len(having) == 1:
                    mapping = dict(zip(info.params, obj.args))
                    return subst(info.variants[having[0]][field], mapping), info, (having[0], field)
                return self._unsupported(position, f"Cannot determine the type of '{field}' on {show(obj)}"), None, None
        if isinstance(obj, (TCon, TFn, TParam)):
            self._error(position, f"{show(obj)} has no field '{field}'")
            return _recovery(), None, None
        return _unchecked(), None, None

    def _check_field_access(self, expr: FieldAccess):
        if expr.enum_unit_type is not None:
            info = self.enums.get(expr.enum_unit_type)
            if info is None:
                return _unchecked()
            return TCon(info.name, info.fresh_args(self.level))
        obj = prune(self._check_expr(expr.obj))
        if is_con(obj, "?"):
            self._error(expr.position, f"Check {show(obj)} for none before accessing '{expr.field}'")
            return _recovery()
        if expr.field == "await":
            if isinstance(obj, TUnknown):
                return obj if self._require_specific(obj, expr.position, "awaiting it") else _recovery()
            result = self._fresh()
            if not self._try_unify(obj, TCon("Promise", [result], ESet("var", self.level))):
                self._error(expr.position, f"'.await' needs a Promise, found {show(obj)}")
                return _unchecked()
            promise = prune(obj)
            if isinstance(promise, TCon):
                self._raise(promise.throws, expr.position)
            return result
        field = self._field_type(obj, expr.field, expr.position)[0]
        self.field_types[expr.position] = (obj, field)
        return field

    # -- indexing ----------------------------------------------------------

    def _check_index(self, operation):
        receiver, arguments = operation.evaluate(lambda expr, _: self._check_expr(expr))
        positions = tuple(expr.position for expr in operation.operands[1:])
        return self._check_index_access(
            receiver, operation.syntax.obj.position, tuple(zip(arguments, positions)), operation.syntax.position,
            write=operation.dispatch is WRITE, bracket=True,
        )

    def _check_index_path_call(self, expr: MethodCall):
        receiver_expr, args = expr.dynamic_operands()
        receiver = self._check_expr(receiver_expr)
        write = expr.trait_name == "IndexAssign"
        if not expr.kwargs and not self._has_spread(args, ()) and not isinstance(receiver_expr, SpreadArg):
            arguments = tuple((self._check_expr(arg), arg.position) for arg in args)
            return self._check_index_access(
                receiver, receiver_expr.position, arguments, expr.position, write=write, bracket=False,
            )
        # Named arguments and spreads use the normal method argument binder.
        if not self._require_specific(receiver, expr.position, "indexing it"):
            self._check_args_only(args, expr.kwargs)
            return _recovery()
        sig = self._method_sig(receiver, expr.method, expr.trait_name)
        if sig is None:
            receiver = prune(receiver)
            if self._builtin_index_sig(receiver, _unchecked(), write) is not None:
                self._check_args_only(args, expr.kwargs)
                return self._unsupported(expr.position, "Cannot verify built-in index arguments in this call form")
            self._missing_index_trait(receiver, expr.trait_name, expr.position)
        else:
            self.method_types[expr.position] = sig
        return self._call_bound(sig, receiver, receiver_expr.position, args, expr.kwargs, expr.position)

    def _check_index_access(self, receiver, receiver_position, arguments, position, *, write, bracket):
        receiver = prune(receiver)
        if isinstance(receiver, TVar):
            # Keep the result and the error-set edge live across generalization.
            # Future constraints can bind the receiver even after this block exits.
            for argument, _ in arguments:
                self.u._lower_levels(argument, receiver.level)
            self.u.commit()
            index = _PendingIndex(
                receiver, receiver_position, arguments, position, write, bracket, TVar(0), ESet("acc", 0),
                tuple(node.id for node in self._accs()[1:]),
            )
            self.pending_indexes.append(index)
            receiver.constraints.append(index)
            self._raise(index.errors, position)
            return index.result
        result, errors = self._resolve_index(receiver, receiver_position, arguments, position, write, bracket)
        self._raise(errors, position)
        if errors is not None and errors.names == {UNKNOWN_ERROR}:
            self.unknown_sites.append((position, tuple(node.id for node in self._accs()[1:])))
        return result

    def _retry_index(self, index: _PendingIndex, *, final=False) -> None:
        if index.done:
            return
        receiver = prune(index.receiver)
        if isinstance(receiver, TVar) and not final:
            if index not in receiver.constraints:
                receiver.constraints.append(index)
            return
        index.done = True
        result, errors = self._resolve_index(
            receiver, index.receiver_position, index.arguments, index.position, index.write, index.bracket,
            error_sink=index.errors,
        )
        self._expect(result, index.result, index.position, "in the indexed value")
        if errors is not None:
            self.u.flow(errors, index.errors, EMPTY)
            self.u.commit()
            if errors.names == {UNKNOWN_ERROR}:
                self.unknown_sites.append((index.position, index.catches))

    @staticmethod
    def _builtin_index_sig(receiver, key, write, strict_nullability=False):
        key = prune(key)
        is_range = isinstance(key, TCon) and key.name in _RANGE_TYPES
        if not write and is_range and any(is_con(receiver, t) for t in ("Vector", "String", "Bytes")):
            return TFn([receiver, key], receiver, names=("self", "key"))
        if is_con(receiver, "Map"):
            key_type, item = receiver.args
        elif is_con(receiver, "Vector"):
            key_type, item = NUMBER, receiver.args[0]
        elif is_con(receiver, "Bytes"):
            key_type, item = NUMBER, NUMBER
        elif not write and is_con(receiver, "String"):
            key_type, item = NUMBER, STRING
        else:
            return None
        if write:
            return TFn([receiver, key_type, item], NONE, names=("self", "key", "value"))
        return TFn([receiver, key_type], nullable(item) if strict_nullability else item, names=("self", "key"))

    def _missing_index_trait(self, receiver, trait, position):
        if isinstance(receiver, TUnknown):
            return
        if is_con(receiver, "?"):
            self._error(position, f"Check {show(receiver)} for none before indexing")
            return
        if isinstance(receiver, TVar):
            self.diagnostics.append(TypeDiagnostic("implicit", f"Cannot infer the receiver's type for {trait}", position))
        elif isinstance(receiver, TParam):
            message = f"Type parameter {show(receiver)} needs an {trait} bound"
            kind = "implicit" if receiver not in self.index_bounds else "mismatch"
            self.diagnostics.append(TypeDiagnostic(kind, message, position))
        elif trait == "IndexAssign" and isinstance(receiver, TCon) and receiver.name in ("Number", "String", "Bool", "None"):
            self._error(position, f"{show(receiver)} doesn't support index assignment")
        else:
            self._error(position, f"{show(receiver)} does not implement trait {trait}")

    def _resolve_index(self, receiver, receiver_position, arguments, position, write, bracket, *, error_sink=None):
        dispatch = WRITE if write else READ
        trait, method = dispatch.required_trait, dispatch.method
        if isinstance(receiver, TUnknown):
            return (receiver if self._require_specific(receiver, position, "indexing it") else _recovery()), None
        key = arguments[0][0] if arguments else _unchecked()
        sig = self._builtin_index_sig(receiver, key, write, self._strict_at(position))
        builtin = sig is not None
        if sig is None and isinstance(receiver, TParam):
            bound = self.index_bounds.get(receiver, {}).get(trait)
            if bound is not None:
                key_type, item = bound
                errors = ESet("acc", self.level, {UNKNOWN_ERROR})
                if write:
                    sig = TFn([receiver, key_type, item], NONE, names=("self", "key", "value"), throws=errors)
                else:
                    sig = TFn([receiver, key_type], item, names=("self", "key"), throws=errors)
        if sig is None:
            sig = self._method_sig(receiver, method, trait)
        if sig is None:
            self._missing_index_trait(receiver, trait, position)
            return _recovery(), None
        if isinstance(sig, TUnknown):
            return sig, None
        if bracket:
            self.index_types[position] = (trait, method, sig)
        else:
            self.method_types[position] = sig
        bound = self._bind_method(sig, receiver, receiver_position)
        fixed, params = self._positional_parameters(bound, len(arguments))
        if len(arguments) < bound.required:
            self._error(position, f"Too few arguments to {trait}.{method}: expected {bound.required}, found {len(arguments)}")
        elif len(arguments) > fixed and not bound.rest & 1:
            self._error(position, f"Too many arguments to {trait}.{method}: expected {fixed}, found {len(arguments)}")
        for i, ((actual, arg_position), param) in enumerate(zip(arguments, params)):
            context = "in an argument"
            if builtin and bracket:
                context = ("in the key" if is_con(receiver, "Map") else "in the index") if i == 0 else ""
            self._check_argument(actual, param, arg_position, context, error_sink=error_sink)
        return bound.ret, bound.throws

    # -- control flow --------------------------------------------------------

    def _join(self, types: list, position: int):
        """The type of an if/match: every branch's type unified. Branches
        that disagree make it an implicit Unknown, without an error, since
        the value may never be used."""
        live = [t for t in types if not is_con(prune(t), "Never")]
        if not live:
            return NEVER
        if len(live) == 1:
            return live[0]
        has_none = False
        if self.u.strict_nullability:
            has_none = any(is_con(prune(t), "None") or is_con(prune(t), "?") for t in live)
            live = [prune(t).args[0] if is_con(prune(t), "?") else t for t in live if not is_con(prune(t), "None")]
            if not live:
                return NONE
        result = self._fresh()
        for t in live:
            if not self._try_assign(t, result):
                return TUnknown("implicit", position, "the branches' values")
        return nullable(result) if has_none else prune(result)

    def _condition_paths(self, cond):
        """Check each operand once and return refinements for true and false exits."""
        short_value = cond.dispatch()[1] if isinstance(cond, Binary) else None
        if short_value is not None:
            left_true, left_false = self._condition_paths(cond.lhs)
            self.narrowed = left_false if short_value else left_true
            right_true, right_false = self._condition_paths(cond.rhs)
            if short_value:
                return self._common_refinements([left_true, right_true]), right_false
            return right_true, self._common_refinements([left_false, right_false])
        self._check_expr(cond)
        after = self.narrowed.copy()
        self._narrow_absence_test(cond, truth=True)
        true_path = self.narrowed
        self.narrowed = after
        self._narrow_absence_test(cond, truth=False)
        return true_path, self.narrowed

    def _check_if(self, expr: IfStmt, hint, used: bool):
        types, paths = [], []
        for cond, block in ((expr.cond, expr.then), *expr.elifs):
            self.narrowed, next_path = self._condition_paths(cond)
            t = self._check_block(block, hint)
            types.append(t)
            if not is_con(prune(t), "Never"):
                paths.append(self.narrowed)
            self.narrowed = next_path
        if expr.else_ is not None:
            types.append(self._check_block(expr.else_, hint))
        else:
            types.append(NONE)
        if not is_con(prune(types[-1]), "Never"):
            paths.append(self.narrowed)
        self.narrowed = self._common_refinements(paths)
        if not used:
            return NEVER if all(is_con(prune(t), "Never") for t in types) else NONE
        return self._join(types, expr.position)

    @staticmethod
    def _common_refinements(paths):
        if not paths:
            return {}
        return {name: t for name, t in paths[0].items() if all(path.get(name) is t for path in paths[1:])}

    @staticmethod
    def _is_none_expr(expr):
        return isinstance(expr, EnumLit) and (expr.type_name, expr.variant) == ("Option", "none")

    def _narrow_absence_test(self, cond, *, truth: bool) -> None:
        if not isinstance(cond, Binary) or cond.op not in ("eq", "neq"):
            return
        if self._is_none_expr(cond.rhs):
            ident = cond.lhs
        elif self._is_none_expr(cond.lhs):
            ident = cond.rhs
        else:
            if truth == (cond.op == "eq"):
                self._narrow_type_test(cond.lhs, cond.rhs)
                self._narrow_type_test(cond.rhs, cond.lhs)
            return
        if not isinstance(ident, Ident):
            return
        symbol = self._sym(ident.position)
        declared = prune(self.narrowed.get(symbol) or self._ident_type(ident))
        if symbol is not None and is_con(declared, "?"):
            absent = truth == (cond.op == "eq")
            self.narrowed[symbol] = NONE if absent else declared.args[0]

    def _narrow_type_test(self, call, target) -> None:
        # Only the standard reflection native proves runtime type identity.
        pp = self.r._pp
        prefix = pp.std_prefix("reflect") if pp is not None else None
        if prefix is None or not isinstance(call, Call) or not isinstance(call.callee, Ident):
            return
        if call.callee.name != prefix + "type_of" or call.kwargs or len(call.args) != 1:
            return
        if self._sym(call.callee.position) in self.assigned_symbols:
            return
        value = call.args[0]
        if not isinstance(value, Ident) or not isinstance(target, Ident) or target.type_value is None:
            return
        symbol = self._sym(value.position)
        declared = prune(self.narrowed.get(symbol) or self._ident_type(value))
        if symbol is None or not isinstance(declared, TUnknown):
            return
        inner = self._type_value_type(target.type_value).args[0]
        if isinstance(inner, TCon):
            # Runtime type identity does not expose generic arguments.
            self.narrowed[symbol] = TCon(inner.name, [TUnknown("erased") for _ in inner.args])

    def _check_match(self, expr: MatchStmt, hint, used: bool):
        scrutinee = self._check_expr(expr.scrutinee)
        types, paths = [], []
        fallthrough = self.narrowed.copy()
        valid_patterns = True
        for arm in expr.arms:
            self.narrowed = fallthrough.copy()
            before = len(self.diagnostics)
            self._check_pattern(arm.pattern, scrutinee)
            valid_patterns &= len(self.diagnostics) == before
            self._narrow_match_subject(expr.scrutinee, scrutinee, arm.pattern)
            if arm.guard is not None:
                before_guard = self.narrowed.copy()
                self._check_expr(arm.guard)
                fallthrough = {
                    symbol: t for symbol, t in fallthrough.items()
                    if self.narrowed.get(symbol) is before_guard.get(symbol)
                }
            t = self._check_block(arm.body, hint)
            types.append(t)
            if not is_con(prune(t), "Never"):
                paths.append(self.narrowed)
        self.narrowed = self._common_refinements(paths)
        if valid_patterns and not self._in_prelude(expr.position):
            self.matches.append((expr, scrutinee))
        if not used:
            return NEVER if types and all(is_con(prune(t), "Never") for t in types) else NONE
        return self._join(types, expr.position)

    def _narrow_match_subject(self, subject, typ, pattern) -> None:
        if not isinstance(subject, Ident):
            return
        symbol = self._sym(subject.position)
        if symbol is None:
            return
        typ = prune(typ)
        narrowed = None
        if isinstance(pattern, EnumPat) and (pattern.type_name, pattern.variant) == ("Option", "none"):
            narrowed = NONE
        elif isinstance(pattern, (EnumPat, StructPat)):
            actual = prune(typ.args[0]) if is_con(typ, "?") else typ
            if is_con(actual, pattern.type_name):
                narrowed = actual
            else:
                info = self.enums.get(pattern.type_name) or self.structs.get(pattern.type_name)
                if info is not None:
                    narrowed = self._pattern_instance(info, actual)
        elif isinstance(pattern, (NumberLit, StringLit, BoolLit)):
            narrowed = self._check_expr(pattern)
        if narrowed is not None:
            self.narrowed[symbol] = narrowed

    def _check_match_coverage(self) -> None:
        coverage = Coverage(self.structs, self.enums)
        for expr, scrutinee in self.matches:
            rows = []
            types = (scrutinee,)
            for arm in expr.arms:
                row = (coverage.pattern(arm.pattern, scrutinee),)
                guard = arm.guard
                if (isinstance(guard, BoolLit) and not guard.value) or coverage.witness(rows, row, types) is None:
                    self._warn(arm.pattern.position, "Unreachable match arm")
                elif guard is None or isinstance(guard, BoolLit):
                    rows.append(row)
            domain = coverage.constructors(scrutinee)
            if domain is None:
                subject = prune(scrutinee)
                known_open = isinstance(subject, (TCon, TParam)) or (
                    isinstance(subject, TUnknown) and subject.kind == "explicit"
                )
                if not known_open or coverage.witness(rows, (None,), types) is None:
                    continue
                message = "Match may be incomplete. Add a fallback arm."
                branches = ("_",)
            else:
                examples, branches = [], []
                for constructor in domain:
                    pattern = Pattern(constructor.key, (None,) * len(constructor.fields))
                    missing = coverage.witness(rows, (pattern,), types)
                    if missing is not None:
                        examples.append(coverage.describe(missing[0], scrutinee))
                        branches.append(coverage.describe(pattern, scrutinee))
                if not examples:
                    continue
                message = "Non-exhaustive match. Missing: " + ", ".join(examples)
            self.diagnostics.append(TypeDiagnostic(
                "warning", message, expr.position, (expr.end_position, tuple(branches)),
            ))

    def _check_try(self, expr: TryExpr, hint, used: bool):
        """M25 (docs/ERRORS.md; minimal -- error-set checking is M26): catch
        form -> check the body and each arm like `_check_match` (a
        `TypePat`'s scrutinee type is the implicit Unknown, unchecked --
        the value's real runtime type test happens at runtime, not here).
        Else form -> join the body and the fallback, exactly like
        `try/else` sugars to `try { E } catch { _ => { F } }`."""
        # M26: the body's errors go to their own set; what the arms don't
        # fully handle flows on to the enclosing one (the arms' own errors
        # go there directly).
        handler_entry = self._stable_refinements()
        body_errors = ESet("acc", self.level, position=expr.position)
        accs = self._accs()
        accs.append(body_errors)
        try:
            body_type = (
                self._check_block(expr.body, hint)
                if isinstance(expr.body, Block)
                else self._check_expr(expr.body, hint)
            )
        finally:
            accs.pop()
        types = [body_type]
        paths = [self.narrowed] if not is_con(prune(body_type), "Never") else []
        if expr.fallback is not None:
            handled = ALL
            self.narrowed = handler_entry.copy()
            fallback_type = self._check_expr(expr.fallback, hint)
            types.append(fallback_type)
            if not is_con(prune(fallback_type), "Never"):
                paths.append(self.narrowed)
        else:
            handled = self._handled(expr.arms)
            for arm in expr.arms:
                self.narrowed = handler_entry.copy()
                named = self._arm_type_name(arm.pattern)
                if named is not None:
                    self.arm_checks.append((body_errors, named, arm.pattern.position))
                self._check_pattern(arm.pattern, _unchecked())
                if isinstance(arm.pattern, BindPat):
                    self.rethrow[self._sym(arm.pattern.position)] = body_errors
                if arm.guard is not None:
                    self._check_expr(arm.guard)
                arm_type = self._check_block(arm.body, hint)
                types.append(arm_type)
                if not is_con(prune(arm_type), "Never"):
                    paths.append(self.narrowed)
        if "*" in handled:
            self.catch_all.add(body_errors.id)
        self._raise(body_errors, expr.position, handled)
        self.narrowed = self._common_refinements(paths)
        if not used:
            return NEVER if types and all(is_con(prune(t), "Never") for t in types) else NONE
        return self._join(types, expr.position)

    def _loops(self) -> list:
        return self.fn_stack[-1].loops if self.fn_stack else self.main_loops

    def _run_loop(self, body: Block):
        loop = _Loop(self._fresh())
        self._loops().append(loop)
        try:
            self._check_block(body)
        finally:
            self._loops().pop()
        return loop

    def _check_while(self, expr: WhileStmt, used: bool):
        entry = self._stable_refinements()
        self.narrowed = entry.copy()
        self._check_expr(expr.cond)
        self._narrow_absence_test(expr.cond, truth=True)
        loop = self._run_loop(expr.body)
        self.narrowed = entry
        endless = isinstance(expr.cond, BoolLit) and expr.cond.value
        if endless and not loop.broke:
            return NEVER
        if not endless:
            if self.u.strict_nullability:
                return nullable(loop.var) if used and loop.broke else NONE
            self._note_none(loop.var)
        return prune(loop.var) if used else NONE

    # -- M44: threads ---------------------------------------------------------

    def _warn(self, position: int, message: str) -> None:
        self.diagnostics.append(TypeDiagnostic("warning", message, position))

    @staticmethod
    def _known(t) -> bool:
        """A type the checker knows (not Unknown, an unsolved variable or
        the type of a bare `none`)."""
        return not isinstance(t, (TUnknown, TVar)) and not is_con(t, "None")

    def _is_std_thread_type(self, t, name: str) -> bool:
        pp = getattr(self.r, "_pp", None)
        prefix = pp.std_prefix("thread") if pp is not None and hasattr(pp, "std_prefix") else None
        return prefix is not None and isinstance(t, TCon) and t.name == prefix + name

    def _check_for(self, expr: ForStmt, used: bool):
        iterable = prune(self._check_expr(expr.iterable))
        entry = self._stable_refinements()
        self.narrowed = entry.copy()
        element = self._element_type(iterable, Iteration(expr))
        value_symbol = self._sym(expr.value_position)
        if expr.value_type is not None:
            declared = self._convert(expr.value_type)
            self._expect(element, declared, expr.value_position, "in the loop variable")
            element = declared
        self._declare(value_symbol, element, expr.value_position, f"'{expr.value_name}'")
        if expr.index_name is not None:
            index_type = NUMBER
            if expr.index_type is not None:
                index_type = self._convert(expr.index_type)
                self._expect(NUMBER, index_type, expr.index_position, "in the loop index")
            self._declare(self._sym(expr.index_position), index_type, expr.index_position, f"'{expr.index_name}'")
        loop = self._run_loop(expr.body)
        self.narrowed = entry
        if self.u.strict_nullability:
            return nullable(loop.var) if used and loop.broke else NONE
        self._note_none(loop.var)
        return prune(loop.var) if used else NONE

    def _element_type(self, iterable, iteration: Iteration):
        position = iteration.syntax.iterable.position
        if isinstance(iterable, TCon) and iterable.name in iteration.element_types:
            element = iteration.element_types[iterable.name]
            if isinstance(element, int):
                return iterable.args[element]
            return PRIMITIVES[element]
        if isinstance(iterable, TUnknown):
            return iterable if self._require_specific(iterable, position, "iterating over it") else _recovery()
        if is_con(iterable, "?"):
            self._error(position, f"Check {show(iterable)} for none before iterating")
            return _recovery()
        if isinstance(iterable, TCon) and iterable.name in ("Number", "Bool", "None", "ToRange", "Option", "Promise"):
            self._error(position, f"{show(iterable)} can't be iterated")
        elif isinstance(iterable, TFn):
            self._error(position, f"{show(iterable)} can't be iterated")
        # A user Iterable (M23), a type parameter, or not known yet.
        return self._unsupported(position, f"Cannot infer the iteration element type of {show(iterable)}")

    # -- patterns ------------------------------------------------------------

    def _pattern_instance(self, info, subject):
        if isinstance(subject, TUnknown) and subject.kind in ("explicit", "erased"):
            return TCon(info.name, [TUnknown("erased") for _ in info.params])
        return TCon(info.name, info.fresh_args(self.level))

    def _check_pattern(self, pattern, t) -> None:
        outer = prune(t)
        if is_con(outer, "?") and not isinstance(pattern, (BindPat, WildcardPat)):
            t = outer.args[0]
        if isinstance(pattern, WildcardPat):
            return
        if isinstance(pattern, (NumberLit, StringLit, BoolLit)):
            literal = self._check_expr(pattern)
            if not self._try_assign(literal, t):
                self._error(pattern.position, f"Pattern of type {show(literal)} can't match a value of type {show(t)}")
            return
        if isinstance(pattern, RangePat):
            bound = pattern.lo if pattern.lo is not None else pattern.hi
            if bound is not None:
                literal = self._check_expr(bound)
                if not self._try_assign(literal, t):
                    self._error(
                        pattern.position, f"Range pattern of {show(literal)} can't match a value of type {show(t)}"
                    )
            return
        if isinstance(pattern, BindPat):
            self._declare(self._sym(pattern.position), t, pattern.position, f"'{pattern.name}'")
            return
        if isinstance(pattern, StructPat):
            info = self.structs.get(pattern.type_name)
            if info is None:
                for _name, sub in pattern.fields:
                    self._check_pattern(sub, _unchecked())
                return
            instance = self._pattern_instance(info, prune(t))
            if not self._try_unify(instance, t):
                self._error(pattern.position, f"Pattern '{info.name}' can't match a value of type {show(t)}")
            mapping = dict(zip(info.params, instance.args))
            for name, sub in pattern.fields:
                self._check_pattern(sub, subst(info.fields.get(name, _unchecked()), mapping))
            return
        if isinstance(pattern, EnumPat):
            if pattern.type_name == "Option" and pattern.variant == "none":
                return  # `none` can be anything's value
            info = self.enums.get(pattern.type_name)
            fields = info.variants.get(pattern.variant) if info is not None else None
            if fields is None:
                for _name, sub in pattern.fields:
                    self._check_pattern(sub, _unchecked())
                return
            instance = self._pattern_instance(info, prune(t))
            if not self._try_unify(instance, t):
                self._error(
                    pattern.position,
                    f"Pattern '{info.name}.{pattern.variant}' can't match a value of type {show(t)}",
                )
            mapping = dict(zip(info.params, instance.args))
            for name, sub in pattern.fields:
                self._check_pattern(sub, subst(fields.get(name, _unchecked()), mapping))
            return
        if isinstance(pattern, TypePat):
            # M25: binds `name` to the named type's instance type (not
            # unified against `t` -- a catch arm's scrutinee type is the
            # implicit Unknown, see `_check_try`).
            if pattern.name is None:
                return
            info = self.structs.get(pattern.type_name) or self.enums.get(pattern.type_name)
            instance = TCon(pattern.type_name, info.fresh_args(self.level)) if info is not None else _unchecked()
            self._declare(self._sym(pattern.position), instance, pattern.position, f"'{pattern.name}'")
            return

    # -- errors (M26, docs/ERRORS.md) -----------------------------------------

    def _accs(self) -> list:
        return self.fn_stack[-1].accs if self.fn_stack else self.main_accs

    def _raise(self, node, position: int, excluded: frozenset = EMPTY) -> None:
        """The errors in `node` (minus `excluded`) can be thrown here."""
        if node is None:
            return
        accs = self._accs()
        self.u.flow(node, accs[-1], excluded)
        self.u.commit()
        if accs is self.main_accs and len(accs) == 1:
            self.sites.append((position, node, excluded))

    def _raise_names(self, names, position: int) -> None:
        self._raise(ESet("acc", self.level, names), position)

    def _raise_unknown(self, position: int) -> None:
        """Something the checker can't see through may throw here."""
        self._raise_names({UNKNOWN_ERROR}, position)
        self.unknown_sites.append((position, [n.id for n in self._accs()[1:]]))

    def _is_error_type(self, name: str) -> bool:
        entry = self.impl_methods.get(name)
        return entry is not None and "Error" in entry["traits"]

    def _sealed(self, texprs: list, position: int):
        """A written `throws A | B` (or `throws never`, `[]`) list; None when
        it names a type parameter (`throws E` in a generic function), which
        the checker infers instead, like an unwritten clause."""
        names = []
        for texpr in texprs:
            name = getattr(texpr, "name", None)
            if name is None:
                continue
            if any(name in scope for scope in self.tparams):
                return None
            if name != "Unknown" and name != "RuntimeError":
                names.append(name)
                self.throws_names.append((name, getattr(texpr, "position", position)))
        return ESet("sealed", self.level, declared=names, position=position)

    def _check_throw(self, expr: ThrowExpr) -> None:
        value = expr.value
        if isinstance(value, Ident):
            symbol = self._sym(value.position)
            if symbol in self.rethrow:
                # Re-throwing what a catch-all arm caught.
                self._check_expr(value)
                self._raise(self.rethrow[symbol], expr.position)
                return
        t = prune(self._check_expr(value))
        if isinstance(t, TCon):
            if t.name == "RuntimeError":
                return  # runtime errors are catchable but never tracked
            if t.name in ("Never",):
                return
            if not self._is_error_type(t.name):
                self._error(value.position, f"{show(t)} doesn't implement Error, so it can't be thrown")
                return
            self._raise_names({t.name}, expr.position)
        elif isinstance(t, TFn):
            self._error(value.position, f"{show(t)} doesn't implement Error, so it can't be thrown")
        elif isinstance(t, TUnknown) and t.kind in ("unchecked", "recovery"):
            return
        elif not self._require_specific(t, value.position, "throwing it"):
            self._raise_names({UNKNOWN_ERROR}, expr.position)
            return
        else:
            self._raise_unknown(expr.position)

    @staticmethod
    def _irrefutable(pattern) -> bool:
        return isinstance(pattern, (WildcardPat, BindPat))

    def _arm_type_name(self, pattern):
        """The error type a catch arm's pattern names, if any."""
        if isinstance(pattern, (TypePat, StructPat, EnumPat)):
            return pattern.type_name
        return None

    def _handled(self, arms: list) -> frozenset:
        """The error types a `try`'s arms fully handle: unguarded arms
        covering a whole type (`e: T`, `T { .. }` with only bindings, or
        every variant of an enum), or everything (`_`/`e`)."""
        handled = set()
        variants: dict = {}
        for arm in arms:
            if arm.guard is not None:
                continue
            p = arm.pattern
            if self._irrefutable(p):
                return ALL
            if isinstance(p, TypePat):
                handled.add(p.type_name)
            elif isinstance(p, StructPat) and all(self._irrefutable(sub) for _n, sub in p.fields):
                handled.add(p.type_name)
            elif isinstance(p, EnumPat) and all(self._irrefutable(sub) for _n, sub in p.fields):
                variants.setdefault(p.type_name, set()).add(p.variant)
        for name, covered in variants.items():
            info = self.enums.get(name)
            if info is not None and covered >= set(info.variants):
                handled.add(name)
        return frozenset(handled)

    def _report_errors(self) -> None:
        roots = [self.main_accs[0]]
        roots += [node for _p, node, _e in self.sites]
        roots += [n for check in self.throw_checks for n in check[:2]]
        roots += [node for node, _position, _name in self.unannotated_exports]
        roots += [node for node, _n, _p in self.arm_checks]
        for table in (self.decl_types, self.method_types):
            for t in table.values():
                roots += esets(t)
        for _trait, _method, sig in self.index_types.values():
            roots += esets(sig)
        for obj, field in self.field_types.values():
            roots += esets(obj) + esets(field)
        for t in self.env.values():
            roots += esets(t.type if isinstance(t, Scheme) else t)
        solve(roots)

        for node, position, name in self.unannotated_exports:
            names = sorted(node.solved - {UNKNOWN_ERROR})
            if names:
                listing = " | ".join(names)
                self.diagnostics.append(
                    TypeDiagnostic("implicit", f"Exported function '{name}' needs a throws clause (throws {listing})", position)
                )
        for position, node, excluded in self.sites:
            names = sorted(_minus_ex(node.solved, excluded) - {UNKNOWN_ERROR})
            if names:
                self.diagnostics.append(
                    TypeDiagnostic("unhandled", f"Unhandled error: {', '.join(names)}", position)
                )
        for source, sealed, position, whose in self.throw_checks:
            extra = sorted(source.solved - sealed.declared - {UNKNOWN_ERROR})
            if not extra:
                continue
            listed = ", ".join(extra)
            if whose is not None:
                message = f"{whose} can throw {listed}, which isn't in its throws list"
            else:
                allowed = " | ".join(sorted(sealed.declared)) or "never"
                message = f"This function can throw {listed}, but its expected type only allows throws {allowed}"
            self.diagnostics.append(TypeDiagnostic("unhandled", message, position))
        for name, position in self.throws_names:
            if not self._is_error_type(name):
                self._error(position, f"{name} doesn't implement Error, so it can't be in a throws list")
        for node, name, position in self.arm_checks:
            if name == "RuntimeError" or UNKNOWN_ERROR in node.solved or name in node.solved:
                continue
            self.diagnostics.append(TypeDiagnostic("warning", f"{name} is never thrown here", position))
        for position, enclosing in self.unknown_sites:
            if any(i in self.catch_all for i in enclosing):
                continue
            self.diagnostics.append(
                TypeDiagnostic("implicit", "Can't infer what this throws; annotate it", position)
            )

    # -- the explicit level ------------------------------------------------

    def _report_implicit(self) -> None:
        """Every declaration whose type ended up containing something the
        checker couldn't infer: an unbound variable (that never even saw
        `none`) or an implicit Unknown. Each such hole is reported once, at
        the first declaration (by position) it appears in."""
        seen_vars = set()
        seen_unknowns = set()
        for position, what, t in sorted(self.decls, key=lambda d: d[0]):
            if self._in_prelude(position):
                continue
            bad = False
            for var in free_vars(t):
                if var.none_seen or var.id in seen_vars:
                    continue
                seen_vars.add(var.id)
                bad = True
            for unknown in unknowns(t):
                if unknown.kind != "implicit" or id(unknown) in seen_unknowns:
                    continue
                seen_unknowns.add(id(unknown))
                bad = True
            if bad:
                self.diagnostics.append(
                    TypeDiagnostic("implicit", f"Can't infer the type of {what}; annotate it", position)
                )
