"""The Mah VM -- executes a `.mahc` `Program` exactly as specified by
docs/MAHC_FORMAT.md #5/#6. This module (and everything it imports) may
depend only on `mah.runtime_values`, `mah.bytecode.*`, `mah.natives`, and
the stdlib -- **never** `mah.compiler`, `mah.preprocessor`, or `mah.lsp` --
so a `.mahc` file is a complete, self-describing program: nothing about
how it got compiled leaks into how it runs (see
`tests/test_bytecode.py`'s VM-independence subprocess check, and
docs/MAHC_FORMAT.md #1's "portable" design goal).

Two public entry points: `run_bytes(data)` (decode + run) and
`run_program(program)` (run an already-decoded/already-built `Program`
directly -- used by `mah run`'s in-process path once it already has bytes
it just encoded, and by tests that build a `Program` by hand).

Pipeline: `_link(program)` resolves every instruction's string/constant/
type/function/native indices into direct Python values ONCE at load time
(see `_link_instr` and friends below), producing a flat list of ready-to-
execute tuples the step loop just pattern-matches on -- mirroring the
pre-M14 interpreter's own IR tuples (same idea, new opcode names, and the
address-operand shape -- `(depth, slot)` pairs read by walking
`Frame.static_parent` -- is unchanged from that design). Native names are
validated against `mah.natives.NATIVES` during linking, and validation
happens for every declared native regardless of whether the program's
control flow ever reaches a use of it -- so a file naming an unsupported
native is rejected before a single instruction runs (see
docs/MAHC_FORMAT.md #3's "fail fast" and `tests/test_bytecode.py`'s
`test_unsupported_native_...` case, which prints something first and
checks stdout is still empty).

Frames/tasks/promises/defer/methods/the scheduler are otherwise a direct
port of the pre-M14 interpreter (see git history / docs/_archive/V2_DESIGN.md's
M1/M9/M10/M12/M13 milestones for the *design* rationale, unchanged here) --
M14 only changes: opcode names/shapes (the bytecode ones instead of
codegen.py's IR tuples), frame slots start filled with the real `none`
value (`NONE_VALUE`) instead of Python `None`, every Number is a
`Decimal`, `eq`/`neq`/`lt`/`gt`/arithmetic/truthiness follow
docs/MAHC_FORMAT.md #5/#6.2 exactly (a Bool is never `==` a Number, a
struct/enum/Function/Promise compares by identity, `lt`/`gt` reject
anything but two Numbers or two Strings), and every runtime error is a
`MahRuntimeError` with a clean, location-free message that the step loop
itself appends `at position ...` to exactly once (see `_step`/`_locate`
below) instead of instructions baking a (meaningless, pre-M14) raw `pc`
into their own error text.
"""

from __future__ import annotations

import bisect
import heapq
import itertools
import queue
import sys
import threading
import time
from decimal import Decimal, DecimalException, DivisionByZero, DivisionImpossible, InvalidOperation, Overflow
from typing import Any, NamedTuple

from .bytecode.decode import decode
from .bytecode.format import MahcFormatError
from .bytecode.program import Program
from . import bytes_methods, string_methods
from .natives import NATIVES, NativeContext
from .process_natives import snapshot_environment
from .test_outcome import TestOutcome
from .runtime_values import (
    BUILTIN_TYPE_NAMES,
    PRIMITIVE_TYPE_NAMES,
    BytesValue,
    Closure,
    EnumInstance,
    Frame,
    MahRuntimeError,
    MahThrow,
    MapValue,
    NONE_VALUE,
    PromiseInstance,
    StructInstance,
    Task,
    TypeValue,
    VectorValue,
    map_key,
    display_name,
    type_name_of,
)
from .reflect_natives import ReflectData

_BINOP_SYMBOLS = {
    "add": "+", "sub": "-", "mul": "*", "div": "/",
    "idiv": "//", "mod": "%", "pow": "**", "lt": "<", "gt": ">",
    "le": "<=", "ge": ">=",  # M17 (1.2)
}


# M44: moved to runtime_values (the thread runtime's copier needs it).
from .runtime_values import ABSENT, _Absent  # noqa: E402,F401


class NativeMethod(NamedTuple):
    """M17: a native (VM-builtin) method-table target that isn't
    `Printable.to_string` -- i.e. one that may take arguments after the
    receiver (docs/MAHC_FORMAT.md #6.7: `String.char_at(i)`). `arity` is
    the argument count EXCLUDING the receiver (0 for `to_string`/`len`/
    `arity`, 1 for `char_at`); `impl` is a plain Python callable taking the
    receiver followed by that many positional values. Wrapping every
    native target this way (even the old arity-0 ones) keeps
    `_bind_method_call`'s native branch uniform instead of hardcoding
    \"natives always take zero extra arguments\", which stopped being true
    the moment `char_at` was added."""

    arity: int
    impl: object
    # M19 (1.3): optional parameters after the `arity` required ones --
    # `((name, default), ...)`. They can be passed positionally or by
    # keyword (`v.copy(deep: true)`); the required ones stay positional-only.
    optional: tuple = ()


def _bind_params(param_count: int, params, values: list, kwargs: list, label: str, rest: int = 0) -> list:
    """docs/MAHC_FORMAT.md #6.1's argument-binding algorithm, exactly --
    shared by every call-shaped opcode (`call`, `callkw`, `callmethod(kw)`,
    `detach(kw)`, `detachmethod(kw)`, and `invoke_sync`). `params` is
    `None` (a 1.0 file: every parameter unnamed and required) or a list of
    `(name, has_default)` parallel to param slots `0..param_count-1`.
    `values` are the positional arguments, in order; `kwargs` is
    `list[(name, value)]`, already evaluated, in call-site order. Returns a
    list of length `param_count` (each slot's bound value, or `ABSENT` for
    a still-unbound defaulted parameter) or raises `MahRuntimeError` with
    the exact wording that section specifies. `label` is the fully
    formatted subject of every message (`"'f'"`, `"function"`, or
    `"method 'm'"`) -- callers decide that, since it depends on context
    (plain call vs. method call) this function has no way to know.

    M41c: `rest` (bit 0 `...`, bit 1 `**`) says the last parameter slot(s)
    are rest parameters: extra positional arguments are collected into the
    first one's Vector and keyword arguments that match no (ordinary)
    parameter into the other's Map, instead of being errors."""
    m = len(values)
    n = param_count
    n_ord = n - (1 if rest & 1 else 0) - (1 if rest & 2 else 0)
    has_any_default = params is not None and any(has_default for _name, has_default in params)
    if not kwargs and not has_any_default and not rest:
        # Old (pre-M16) wording, unconditionally, for the common case with
        # no keyword arguments and no defaulted parameters -- existing
        # tests assert this exact string.
        if m != n:
            raise MahRuntimeError(
                f"Argument Count is invalid. {label} accepts {n} arguments but {m} was given",
                kind="ArgumentError",
            )
        return list(values)
    if m > n_ord and not rest & 1:
        raise MahRuntimeError(
            f"{label} takes at most {n_ord} positional arguments but {m} were given", kind="ArgumentError"
        )
    bound: list = list(values[:n_ord]) + [ABSENT] * (n_ord - m)
    bound_flags = [True] * min(m, n_ord) + [False] * (n_ord - m)
    name_to_index = {pname: i for i, (pname, _has_default) in enumerate(params[:n_ord])} if params else {}
    extra_kwargs: dict = {}
    for k, w in kwargs:
        idx = name_to_index.get(k)
        if idx is None:
            if rest & 2:
                if k in extra_kwargs:
                    raise MahRuntimeError(f"{label} got multiple values for argument '{k}'", kind="ArgumentError")
                extra_kwargs[k] = w
                continue
            raise MahRuntimeError(f"{label} got an unexpected keyword argument '{k}'", kind="ArgumentError")
        if bound_flags[idx]:
            raise MahRuntimeError(f"{label} got multiple values for argument '{k}'", kind="ArgumentError")
        bound[idx] = w
        bound_flags[idx] = True
    for i in range(n_ord):
        if bound_flags[i]:
            continue
        has_default = params[i][1] if params else False
        if not has_default:
            pname = params[i][0] if params else f"#{i}"
            raise MahRuntimeError(f"{label} is missing required argument '{pname}'", kind="ArgumentError")
    if rest & 1:
        bound.append(VectorValue(list(values[n_ord:])))
    if rest & 2:
        bound.append(MapValue({map_key(k): (k, w) for k, w in extra_kwargs.items()}))
    return bound


def _bind_method_call(recv, fn, include_self: bool, name: str, values: list, kwargs: list) -> list:
    """M16: `_bind_params` wrapper for `callmethod(kw)`/`detachmethod(kw)`
    (and the field-closure fallback) -- docs/MAHC_FORMAT.md #6.1's "for
    method calls the counts exclude the receiver and the label is
    `method 'f'`". `recv` is prepended back onto the bound list afterward
    (it's always positionally bound, slot 0, never named in `kwargs`,
    never defaulted) so the caller gets a plain `param_count`-long list
    exactly like a non-method call's, ready for `enter_closure`/
    `spawn_detached`."""
    label = f"method '{name}'" if include_self else f"'{name}'"
    if isinstance(fn, Closure):
        if include_self and fn.rest & 1 and fn.param_count - bin(fn.rest).count("1") == 0:
            # M41c: the receiver is the method's first positional argument; when
            # the function's first parameter is a `...` rest parameter (a
            # wrapper like `fn(...args, **kw)`), it becomes that Vector's
            # first item.
            return _bind_params(fn.param_count, fn.params, [recv] + values, kwargs, label, fn.rest)
        if include_self:
            rest_params = fn.params[1:] if fn.params is not None else None
            bound_rest = _bind_params(fn.param_count - 1, rest_params, values, kwargs, label, fn.rest)
            return [recv] + bound_rest
        return _bind_params(fn.param_count, fn.params, values, kwargs, label, fn.rest)
    # A native target -- always a system-trait/inherent method (`is_method`
    # true), so `include_self` is always true here; never accepts keyword
    # arguments (there are no declared parameter names to bind them to --
    # docs/MAHC_FORMAT.md #6.7). M17: a native's arity (excluding the
    # receiver) may be nonzero (`String.char_at`'s `i`), so this validates
    # against `fn.arity` instead of hardcoding 0.
    if isinstance(fn, NativeMethod) and fn.optional:
        # Same binding rules (and messages) as a Mah function whose last
        # parameters have defaults. Required natives' parameters have no
        # names, so they get unmatchable placeholder names.
        params = [(f"#{i}", False) for i in range(fn.arity)] + [(name, True) for name, _d in fn.optional]
        bound = _bind_params(len(params), params, values, kwargs, label)
        for i, (_name, default) in enumerate(fn.optional):
            if bound[fn.arity + i] is ABSENT:
                bound[fn.arity + i] = default
        return [recv] + bound
    if kwargs:
        raise MahRuntimeError(f"{label} got an unexpected keyword argument '{kwargs[0][0]}'", kind="ArgumentError")
    arity = fn.arity if isinstance(fn, NativeMethod) else 0
    if len(values) != arity:
        raise MahRuntimeError(
            f"Argument Count is invalid. {label} accepts {arity} arguments but {len(values)} was given",
            kind="ArgumentError",
        )
    return [recv] + list(values)


def _call_native(fn, bound: list):
    """Invoke a native method-table target (`fn`, from `find_method`, once
    `isinstance(fn, Closure)` has already been ruled out) -- `fn` is a
    `NativeMethod(arity, impl)` (M17+) or, for exactly the pre-M17
    `Printable.to_string` shape kept for backward source-compatibility
    with any other module still constructing a target tuple by hand, a
    plain callable taking only the receiver."""
    impl = fn.impl if isinstance(fn, NativeMethod) else fn
    return impl(*bound)


# ---------------------------------------------------------------------------
# Linking: Program -> a flat list of directly-executable instruction tuples
# ---------------------------------------------------------------------------

class TypeInfo(NamedTuple):
    kind: int  # 0 = struct, 1 = enum
    name: str
    fields: list | None       # kind 0: declared field names, in order
    variants: list | None     # kind 1: [(variant_name, [field_name, ...]), ...]


class FunctionInfo(NamedTuple):
    entry: int
    slot_count: int
    param_count: int
    name: str | None
    # M16: parallel to param slots 0..param_count-1 -- [(name, has_default),
    # ...], or `None` for a 1.0 file (unnamed, all-required parameters) --
    # see docs/MAHC_FORMAT.md #4.5a.
    params: list | None
    # M41a: this function's FUNCTIONS index, the key into META.
    index: int = 0
    # M41c: rest-parameter flags -- bit 0 `...`, bit 1 `**` (PARAMS, 1.16).
    rest: int = 0


class DebugIndex(NamedTuple):
    # Parallel arrays, sorted by pc (ascending), for a `bisect` lookup of
    # "which run covers this pc" -- see `_locate`.
    pcs: list
    runs: list           # (file_idx, line, col), aligned with `pcs`
    file_paths: list      # file index -> relative path string


class LinkedProgram(NamedTuple):
    constants: list
    types: list
    natives: list          # (name, arity, impl) aligned to native index
    functions: list        # FunctionInfo aligned to function index
    code: list              # directly-executable instruction tuples
    debug: DebugIndex | None
    # M25 (docs/MAHC_FORMAT.md #4.8): (start, end, handler, slot) tuples, in
    # section order (innermost-first) -- see `step_task`'s `_unwind`.
    handlers: list
    # M41a: the optional META section (mah.bytecode.program.Meta, or None),
    # and what `std:reflect` needs to read it.
    meta: object = None
    strings: list = []
    program_types: list = []  # the user types' TypeDecls, parallel to META's type entries


def _convert_const(const, strings: list) -> Any:
    tag = const.tag
    if tag == 0:
        return NONE_VALUE
    if tag == 1:
        return False
    if tag == 2:
        return True
    if tag == 3:
        return Decimal(const.value)
    if tag == 4:
        return Decimal(strings[const.value])
    if tag == 5:
        return strings[const.value]
    raise AssertionError(f"unknown constant tag {tag}")


def _build_types(type_decls: list, strings: list, minor: int) -> list:
    if minor >= 4:
        # M25 (docs/MAHC_FORMAT.md #4.1): `Promise` gains `Failed { error }`,
        # and a new built-in enum `RuntimeError` (index 2) is pre-seeded --
        # user types are numbered from 3. Variant order matches
        # compiler/resolve.py's pre-seeded `enum_decls` exactly.
        infos = [
            TypeInfo(1, "Option", None, [("none", []), ("some", ["value"])]),
            TypeInfo(1, "Promise", None, [("Pending", []), ("Settled", ["value"]), ("Failed", ["error"])]),
            TypeInfo(
                1,
                "RuntimeError",
                None,
                [
                    (name, ["message"])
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
                ],
            ),
        ]
    else:
        infos = [
            TypeInfo(1, "Option", None, [("none", []), ("some", ["value"])]),
            TypeInfo(1, "Promise", None, [("Pending", []), ("Settled", ["value"])]),
        ]
    for t in type_decls:
        name = strings[t.name]
        if t.kind == 0:
            infos.append(TypeInfo(0, name, [strings[f] for f in t.fields], None))
        else:
            infos.append(
                TypeInfo(1, name, None, [(strings[vn], [strings[f] for f in vf]) for vn, vf in t.variants])
            )
    return infos


def _validate_natives(native_refs: list, strings: list) -> list:
    linked = []
    for ref in native_refs:
        name = strings[ref.name]
        entry = NATIVES.get(name)
        if entry is None or entry[0] != ref.arity:
            raise MahcFormatError(f"this VM does not support native '{name}' (arity {ref.arity})")
        linked.append((name, entry[0], entry[1]))
    return linked


from .thread_runtime import ATOMIC_REFUSED_NATIVES, TxRestart, in_atomic  # noqa: E402 -- M45


def _link_instr(instr, strings: list, constants: list, types: list, natives: list, functions: list):
    op = instr.op
    a = instr.args
    if op == "halt":
        return ("halt",)
    if op == "move":
        return ("move", a[0], a[1])
    if op == "loadk":
        return ("loadk", constants[a[0]], a[1])
    if op == "jmp":
        return ("jmp", a[0])
    if op == "jmpf":
        return ("jmpf", a[0], a[1])
    if op == "jmpset":
        return ("jmpset", a[0], a[1])
    if op in ("add", "sub", "mul", "div", "idiv", "mod", "pow", "eq", "neq", "lt", "gt", "le", "ge", "and", "or"):
        return (op, a[0], a[1], a[2])
    if op == "neg":
        return ("neg", a[0], a[1])
    if op == "not":
        return ("not", a[0], a[1])
    if op == "closure":
        return ("closure", functions[a[0]], a[1])
    if op == "call":
        return ("call", a[0], a[1])
    if op == "callkw":
        callee, arg_addrs, kwnames = a
        return ("callkw", callee, arg_addrs, tuple(strings[i] for i in kwnames))
    if op == "callspread":
        return ("callspread", a[0], a[1], a[2])
    if op == "callmethodspread":
        recv, name_idx, vec, kw_map, trait_idx = a
        return (
            "callmethodspread",
            recv,
            strings[name_idx],
            vec,
            kw_map,
            strings[trait_idx] if trait_idx is not None else None,
        )
    if op == "spread":
        return ("spread", a[0], a[1], a[2])
    if op == "decorate":
        return ("decorate", a[0], a[1], a[2], a[3])
    if op == "paramhooks":
        return ("paramhooks", a[0], a[1], a[2])
    if op == "loadtype":
        kind, index, dest = a
        name = types[index].name if kind == 0 else PRIMITIVE_TYPE_NAMES[index]
        return ("loadtype", TypeValue(kind, index, name), dest)
    if op == "ret":
        return ("ret", a[0])
    if op == "retval":
        return ("retval", a[0])
    if op == "callmethod":
        recv, name_idx, args, trait_idx = a
        return ("callmethod", recv, strings[name_idx], args, strings[trait_idx] if trait_idx is not None else None)
    if op == "callmethodkw":
        recv, name_idx, args, kwnames, trait_idx = a
        return (
            "callmethodkw",
            recv,
            strings[name_idx],
            args,
            tuple(strings[i] for i in kwnames),
            strings[trait_idx] if trait_idx is not None else None,
        )
    if op == "defmethod":
        closure_addr, type_idx, trait_idx, name_idx, is_method = a
        return (
            "defmethod",
            closure_addr,
            strings[type_idx],
            strings[trait_idx] if trait_idx is not None else None,
            strings[name_idx],
            is_method,
        )
    if op == "detach":
        return ("detach", a[0], a[1], a[2])
    if op == "detachkw":
        callee, arg_addrs, kwnames, dest = a
        return ("detachkw", callee, arg_addrs, tuple(strings[i] for i in kwnames), dest)
    if op == "detachmethod":
        recv, name_idx, args, trait_idx, dest = a
        return (
            "detachmethod",
            recv,
            strings[name_idx],
            args,
            strings[trait_idx] if trait_idx is not None else None,
            dest,
        )
    if op == "detachmethodkw":
        recv, name_idx, args, kwnames, trait_idx, dest = a
        return (
            "detachmethodkw",
            recv,
            strings[name_idx],
            args,
            tuple(strings[i] for i in kwnames),
            strings[trait_idx] if trait_idx is not None else None,
            dest,
        )
    if op == "await":
        return ("await", a[0], a[1])
    if op == "struct":
        t_idx, values, dest = a
        return ("struct", types[t_idx], values, dest)
    if op == "enum":
        t_idx, variant_idx, values, dest = a
        return ("enum", types[t_idx], variant_idx, values, dest)
    if op == "vector":
        return ("vector", a[0], a[1])
    if op == "map":
        return ("map", a[0], a[1])
    if op == "getfield":
        obj, field_idx, dest = a
        return ("getfield", obj, strings[field_idx], dest)
    if op == "setfield":
        obj, field_idx, src = a
        return ("setfield", obj, strings[field_idx], src)
    if op == "matchstruct":
        value, t_idx, dest = a
        return ("matchstruct", value, types[t_idx], dest)
    if op == "matchenum":
        value, t_idx, variant_idx, dest = a
        return ("matchenum", value, types[t_idx], variant_idx, dest)
    if op == "matchrange":
        value, lo, hi, inclusive, dest = a
        return ("matchrange", value, lo, hi, inclusive, dest)
    if op == "matchtype":
        value, t_idx, dest = a
        return ("matchtype", value, types[t_idx], dest)
    if op == "matchfail":
        return ("matchfail",)
    if op == "deferpush":
        return ("deferpush",)
    if op == "deferadd":
        return ("deferadd", a[0])
    if op == "deferpeek":
        return ("deferpeek", a[0])
    if op == "deferpop":
        return ("deferpop", a[0])
    if op == "deferscopepop":
        return ("deferscopepop",)
    if op == "deferdepth":
        return ("deferdepth", a[0])
    if op == "deferabove":
        return ("deferabove", a[0], a[1])
    if op == "throw":
        return ("throw", a[0])
    if op == "native":
        native_idx, args, dest = a
        name, _arity, impl = natives[native_idx]
        # M45: the natives a transaction may not call (precomputed here)
        return ("native", impl, args, dest, name if name in ATOMIC_REFUSED_NATIVES else None)
    # M44 (1.21): shared variables (docs/MAHC_FORMAT.md #4.6).
    if op == "sharedget":
        index, name_idx, mode, dest = a
        _check_mode(mode, op)
        return ("sharedget", index, strings[name_idx], mode, dest)
    if op == "sharedset":
        return ("sharedset", a[0], strings[a[1]], a[2])
    # M45 (1.21, redefined): transactions.
    if op in ("atomicbegin", "atomicend", "atomicabort", "retry"):
        return (op,)
    raise AssertionError(f"unknown linked opcode {op!r}")


def _check_mode(mode: int, op: str) -> None:
    if mode not in (0, 1):
        raise MahRuntimeError(f"bad mode {mode} for '{op}'", kind="Internal")


def _link_debug(debug, strings: list) -> DebugIndex:
    file_paths = [strings[i] for i in debug.files]
    pcs = [run[0] for run in debug.runs]
    runs = [(run[1], run[2], run[3]) for run in debug.runs]
    return DebugIndex(pcs, runs, file_paths)


def _link(program: Program) -> LinkedProgram:
    strings = program.strings
    constants = [_convert_const(c, strings) for c in program.constants]
    types = _build_types(program.types, strings, program.minor)
    natives = _validate_natives(program.natives, strings)
    functions = [
        FunctionInfo(
            fn.entry,
            fn.slot_count,
            fn.param_count,
            strings[fn.name] if fn.name is not None else None,
            [(strings[name_idx], has_default) for name_idx, has_default in fn.params]
            if fn.params is not None
            else None,
            index,
            fn.rest,
        )
        for index, fn in enumerate(program.functions)
    ]
    code = [_link_instr(instr, strings, constants, types, natives, functions) for instr in program.code]
    debug = _link_debug(program.debug, strings) if program.debug is not None else None
    return LinkedProgram(
        constants,
        types,
        natives,
        functions,
        code,
        debug,
        list(program.handlers),
        program.meta,
        strings,
        program.types,
    )


# ---------------------------------------------------------------------------
# Value helpers -- docs/MAHC_FORMAT.md #5/#6.2/#6.6
# ---------------------------------------------------------------------------

def _is_number(v: Any) -> bool:
    return type_name_of(v) == "Number"


def truthy(v: Any) -> bool:
    """docs/MAHC_FORMAT.md #5: exactly four falsy values -- `false`,
    `none`, the Number `0`, and the empty String -- everything else
    (including every struct/enum instance other than `none` itself, e.g.
    `some(false)`) is truthy."""
    if v is NONE_VALUE:
        return False
    if isinstance(v, bool):
        return v
    if _is_number(v):
        return v != 0
    if isinstance(v, str):
        return v != ""
    return True


def _values_equal(a: Any, b: Any) -> bool:
    """docs/MAHC_FORMAT.md #6.2: Numbers/Strings/Bools compare by value,
    `none` equals only `none`; every other value (struct/enum instances --
    including `some(x)` -- Function, Promise) is equal only to itself. A
    plain identity check (`a is b`) already gives the right answer for
    `none` (the shared `NONE_VALUE` singleton) and for every "identity
    only" case, so only Number/String/Bool need their own branch -- and the
    type-name check up front is what keeps a Bool from ever `==` a Number
    (Python's `bool` is an `int`/`Decimal`-comparable subclass of `int`)."""
    ta, tb = type_name_of(a), type_name_of(b)
    if ta != tb:
        return False
    if ta in ("Number", "String", "Bool"):
        return a == b
    if ta == "Type":
        return a.kind == b.kind and a.index == b.index
    if ta == "Bytes":
        return bytes_methods.equal(a, b)  # M37: by content
    return a is b


def _matchrange(val: Any, lo: Any, hi: Any, inclusive: bool) -> bool:
    """docs/MAHC_FORMAT.md #6.3: `matchrange` -- true iff `val` and every
    PRESENT bound (`lo`/`hi` is the Python `None` "absent" marker set by
    `_decode_operand`'s `A?` kind, never a real Mah value -- a genuine Mah
    `none` is `runtime_values.NONE_VALUE`, a distinct object) are all
    Numbers or all Strings, and `lo` absent or `lo <= val`, and `hi`
    absent, or `val < hi`, or `val <= hi` when `inclusive`. Never raises: a
    value of another type (or a type mismatch against a bound) simply
    doesn't match."""
    if _is_number(val):
        kind_ok = _is_number
    elif isinstance(val, str):
        kind_ok = lambda v: isinstance(v, str)  # noqa: E731
    else:
        return False
    if lo is not None and not kind_ok(lo):
        return False
    if hi is not None and not kind_ok(hi):
        return False
    if lo is not None and not (lo <= val):
        return False
    if hi is not None:
        if inclusive:
            return val <= hi
        return val < hi
    return True


def _format_number(v: Decimal) -> str:
    if v == v.to_integral_value():
        # every digit, without going through `int` (whose str() refuses
        # past 4300 digits and is slow long before that); "5.00" -> "5"
        text = format(v, "f").partition(".")[0]
        return "0" if text == "-0" else text
    return format(v.normalize(), "f")


def _string_char_at(s: str, i: Any) -> str:
    """M17: `String.char_at(i)` -- docs/MAHC_FORMAT.md #6.7. Unicode code
    points, one per index (Python `str` indexing already is code-point
    based) -- `0 <= i < len(s)`, `i` an integer Number."""
    if not _is_number(i):
        raise MahRuntimeError(f"char_at index must be a Number, got {type_name_of(i)}", kind="TypeMismatch")
    if i != i.to_integral_value() or i < 0 or i >= len(s):
        raise MahRuntimeError(
            f"char_at index {_format_number(i)} is out of range for a String of length {len(s)}",
            kind="IndexOutOfRange",
        )
    return s[int(i)]


# -- M19: Vector / Map natives (docs/MAHC_FORMAT.md #6.7/#6.9) ----------------

def _seq_position(n: int, i: Any, type_label: str) -> int | None:
    """The position an index names in a Vector or String of length `n`, or
    `None` when it names no item (fractional, or outside `-n <= i < n`).
    Negative indices count from the end, like Python's: `-1` is the last
    item. A non-Number index is a runtime error rather than `None`: it's
    always a bug."""
    if not _is_number(i):
        raise MahRuntimeError(f"{type_label} index must be a Number, got {type_name_of(i)}", kind="TypeMismatch")
    if i != i.to_integral_value():
        return None
    pos = int(i)
    if pos < 0:
        pos += n
    if pos < 0 or pos >= n:
        return None
    return pos


def _vector_position(vec: VectorValue, i: Any) -> int | None:
    return _seq_position(len(vec.items), i, "Vector")


# The prelude's range structs (`a..b`, `a..=b`, `a..`, `..b`, `..=b`); a
# Vector or String indexed by one of them returns a slice.
_RANGE_TYPE_NAMES = ("Range", "FromRange", "ToRange")


def _is_range(v: Any) -> bool:
    return isinstance(v, StructInstance) and v.type_name in _RANGE_TYPE_NAMES


def _slice_bound(v: Any, type_label: str) -> int:
    if not _is_number(v) or v != v.to_integral_value():
        shown = _format_number(v) if _is_number(v) else type_name_of(v)
        raise MahRuntimeError(f"{type_label} slice bounds must be integer Numbers, got {shown}", kind="TypeMismatch")
    return int(v)


def _slice_bounds(n: int, r: StructInstance, type_label: str) -> tuple[int, int]:
    """`x[a..b]` and friends on a Vector or String of length `n` --
    docs/MAHC_FORMAT.md #6.9. Python's slice rules: a negative bound counts
    from the end, then both bounds are clamped into `0..n`, so a range
    reaching past either end just gives the items that exist (never an
    error). An inclusive end includes the item it names. Returns Python
    `start, stop` (empty when `start >= stop`)."""
    fields = r.fields
    start = _slice_bound(fields["start"], type_label) if "start" in fields else 0
    if start < 0:
        start += n
    if "end" in fields:
        stop = _slice_bound(fields["end"], type_label)
        if stop < 0:
            stop += n
        if fields.get("inclusive") is True:
            stop += 1
    else:
        stop = n
    return min(max(start, 0), n), min(max(stop, 0), n)


def _vector_index(vec: VectorValue, i: Any) -> Any:
    if _is_range(i):
        start, stop = _slice_bounds(len(vec.items), i, "Vector")
        return VectorValue(vec.items[start:stop])  # always a new Vector
    pos = _vector_position(vec, i)
    return NONE_VALUE if pos is None else vec.items[pos]


def _string_index(s: str, i: Any) -> Any:
    """String's native `Index`: `s[i]` is the code point at `i` as a
    one-character String (`none` when `i` names none), `s[a..b]` a
    substring -- the same index and slice rules as a Vector's. Strings are
    immutable, so there's no `IndexAssign`."""
    if _is_range(i):
        start, stop = _slice_bounds(len(s), i, "String")
        return s[start:stop]
    pos = _seq_position(len(s), i, "String")
    return NONE_VALUE if pos is None else s[pos]


def _vector_index_assign(vec: VectorValue, i: Any, value: Any) -> Any:
    if _is_range(i):
        raise MahRuntimeError(
            "Can't assign to a Vector slice (v[a..b] = ...); assign items one at a time", kind="TypeMismatch"
        )
    pos = _vector_position(vec, i)
    if pos is None:
        raise MahRuntimeError(
            f"Vector index {_format_number(i)} is out of range for a Vector of length {len(vec.items)} "
            f"(use push to add items)",
            kind="IndexOutOfRange",
        )
    vec.items[pos] = value
    return NONE_VALUE


def _vector_push(vec: VectorValue, value: Any) -> Any:
    vec.items.append(value)
    return NONE_VALUE


def _vector_push_start(vec: VectorValue, value: Any) -> Any:
    vec.items.insert(0, value)
    return NONE_VALUE


def _vector_pop(vec: VectorValue) -> Any:
    return vec.items.pop() if vec.items else NONE_VALUE


def _vector_pop_start(vec: VectorValue) -> Any:
    return vec.items.pop(0) if vec.items else NONE_VALUE


def _deep_copy(value: Any, memo: dict) -> Any:
    """`copy(deep: true)`: copy Vectors, Maps, and struct/enum instances all
    the way down. Everything else is shared: immutable values, functions,
    `none` (a single shared value), and Promises (scheduler state). `memo`
    maps already-copied objects to their copies, so shared sub-objects stay
    shared in the copy and cycles terminate -- like Python's deepcopy."""
    if value is NONE_VALUE or isinstance(value, PromiseInstance):
        return value
    if isinstance(value, (VectorValue, MapValue, StructInstance, EnumInstance, BytesValue)):
        done = memo.get(id(value))
        if done is not None:
            return done
    if isinstance(value, VectorValue):
        out = VectorValue([])
        memo[id(value)] = out
        out.items = [_deep_copy(v, memo) for v in value.items]
        return out
    if isinstance(value, BytesValue):
        out = BytesValue(value.data)
        memo[id(value)] = out
        return out
    if isinstance(value, MapValue):
        out = MapValue()
        memo[id(value)] = out
        # keys are Strings/Numbers/Bools: immutable, never copied
        out.entries = {k: (key, _deep_copy(v, memo)) for k, (key, v) in value.entries.items()}
        return out
    if isinstance(value, StructInstance):
        out = StructInstance(value.type_name, {})
        memo[id(value)] = out
        out.fields = {k: _deep_copy(v, memo) for k, v in value.fields.items()}
        return out
    if isinstance(value, EnumInstance):
        out = EnumInstance(value.type_name, value.variant, {})
        memo[id(value)] = out
        out.fields = {k: _deep_copy(v, memo) for k, v in value.fields.items()}
        return out
    return value


def _collection_copy(value: Any, deep: Any) -> Any:
    if truthy(deep):
        return _deep_copy(value, {})
    if isinstance(value, VectorValue):
        return VectorValue(list(value.items))
    return MapValue(dict(value.entries))


def _map_key_of(key: Any) -> tuple:
    k = map_key(key)
    if k is None:
        raise MahRuntimeError(f"Map keys must be a String, Number, or Bool, got {type_name_of(key)}", kind="TypeMismatch")
    return k


def _map_index(m: MapValue, key: Any) -> Any:
    entry = m.entries.get(_map_key_of(key))
    return NONE_VALUE if entry is None else entry[1]


def _map_index_assign(m: MapValue, key: Any, value: Any) -> Any:
    k = _map_key_of(key)
    old = m.entries.get(k)
    # an existing key keeps its original spelling (`1` stays `1` after
    # `m[1.0] = ...`) and its position in insertion order
    m.entries[k] = (key if old is None else old[0], value)
    return NONE_VALUE


def _map_remove(m: MapValue, key: Any) -> Any:
    entry = m.entries.pop(_map_key_of(key), None)
    return NONE_VALUE if entry is None else entry[1]


def _spread(target: Any, source: Any, keyword: bool) -> None:
    """M41a `spread` (docs/MAHC_FORMAT.md #6.1): append the items of the
    Vector `source` to the Vector `target` (the positional arguments of a
    spread call), or merge the entries of the Map `source` into the Map
    `target` (its keyword arguments). Anything else is an ArgumentError, as
    is a non-String key or a keyword that's already in `target`."""
    if not keyword:
        if not isinstance(source, VectorValue):
            raise MahRuntimeError(f"'...' needs a Vector, got {type_name_of(source)}", kind="ArgumentError")
        target.items.extend(source.items)
        return
    if not isinstance(source, MapValue):
        raise MahRuntimeError(f"'**' needs a Map, got {type_name_of(source)}", kind="ArgumentError")
    for key, value in source.entries.values():
        if not isinstance(key, str):
            raise MahRuntimeError(f"'**' needs String keys, got a {type_name_of(key)} key", kind="ArgumentError")
        k = map_key(key)
        if k in target.entries:
            raise MahRuntimeError(f"keyword argument '{key}' given more than once", kind="ArgumentError")
        target.entries[k] = (key, value)


def _format_value(val: Any, recurse) -> str:
    """Structural (non-`Printable`-aware) formatting -- `recurse` is called
    for every nested value (an enum payload, a struct field) so `to_str`
    (below) can thread `Printable` dispatch through nested values too."""
    if val is NONE_VALUE:
        return "none"
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, Closure):
        return f"<fn {val.name}>" if val.name else "<fn>"
    if isinstance(val, EnumInstance):
        if val.type_name == "Option" and val.variant == "some":
            return f"some({recurse(val.fields['value'])})"
        if val.fields:
            inner = ", ".join(f"{k}: {recurse(v)}" for k, v in val.fields.items())
            return f"{display_name(val.type_name)}.{val.variant} {{ {inner} }}"
        return f"{display_name(val.type_name)}.{val.variant}"
    if isinstance(val, StructInstance):
        inner = ", ".join(f"{k}: {recurse(v)}" for k, v in val.fields.items())
        return f"{display_name(val.type_name)} {{ {inner} }}"
    if isinstance(val, VectorValue):
        return "[" + ", ".join(recurse(v) for v in val.items) + "]"
    if isinstance(val, MapValue):
        if not val.entries:
            return "[:]"
        return "[" + ", ".join(f"{recurse(k)}: {recurse(v)}" for k, v in val.entries.values()) + "]"
    if isinstance(val, BytesValue):
        return bytes_methods.to_string(val)
    if isinstance(val, Decimal):
        return _format_number(val)
    if isinstance(val, str):
        return val
    if isinstance(val, TypeValue):
        return display_name(val.name)
    return str(val)


# ---------------------------------------------------------------------------
# Frame slot access -- `A` operands are `(depth, slot)` pairs (unchanged
# from the pre-M14 interpreter): walk `static_parent` `depth` times from
# the currently executing frame, then index `.slots[slot]`.
# ---------------------------------------------------------------------------

def _read(frame: Frame, addr):
    depth, slot = addr
    for _ in range(depth):
        frame = frame.static_parent
    return frame.slots[slot]


def _write(frame: Frame, addr, value) -> None:
    depth, slot = addr
    for _ in range(depth):
        frame = frame.static_parent
    frame.slots[slot] = value


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------

def run_bytes(data: bytes, args=()):
    """Decode `data` as a `.mahc` file and run it -- `decode` performs the
    full structural validation of docs/MAHC_FORMAT.md #3/#4 before this
    even gets called. M36: `args` are the program's arguments
    (`process.args()`)."""
    return run_program(decode(data), args)


def run_program(program: Program, args=()):
    linked = _link(program)  # raises MahcFormatError for an unsupported native, before anything runs
    _execute(linked, args=args)


class ProgramExit(BaseException):
    """M36: `process.exit(code)` -- ends the program at once. A
    `BaseException`, so nothing in the step loop (which wraps every
    `Exception` as a Mah RuntimeError) or a Mah `try`/`catch` can catch it;
    pending `defer`s, timers and I/O are abandoned. The CLI turns it into
    the process's exit status, `run_test_bytes` into a failed test."""

    def __init__(self, code: int):
        super().__init__(code)
        self.code = code


class _Timeout(BaseException):
    """M28: a test ran past its deadline. A `BaseException`, so nothing in
    the step loop (which wraps every `Exception` as a Mah RuntimeError)
    can catch it."""


def run_test_bytes(data: bytes, index: int, timeout: float | None = None) -> TestOutcome:
    """M28 (docs/MAHC_FORMAT.md #6.10): run test number `index` of a `mah
    test` build (its TESTS table): the file's top-level declarations first,
    then that test's body, in a fresh VM. `timeout` is in seconds. Raises
    MahcFormatError for a bad file or index; everything the test itself
    does ends up in the returned outcome."""
    program = decode(data)
    if not 0 <= index < len(program.tests):
        raise MahcFormatError(f"no test number {index} (the file has {len(program.tests)})")
    linked = _link(program)
    deadline = time.monotonic() + timeout if timeout is not None else None
    try:
        return _execute(linked, test_slot=program.tests[index].slot, deadline=deadline)
    except _Timeout:
        return TestOutcome("timeout", f"took longer than {timeout:g}s")
    except ProgramExit as exit_:
        return TestOutcome("failed", f"the test called exit({exit_.code})")
    except MahRuntimeError as exc:
        # The file's own top-level code failed before the test ran.
        return TestOutcome("failed", str(exc))


def _is_library_path(path: str) -> bool:
    """The prelude's or a standard library module's DEBUG file path."""
    return path == "<prelude>" or path.startswith("std:")


def _locate_factory(debug: DebugIndex | None):
    if debug is None:
        return lambda pc, message: message

    def locate(pc: int, message: str) -> str:
        idx = bisect.bisect_right(debug.pcs, pc) - 1
        if idx < 0:
            return message
        file_idx, line, col = debug.runs[idx]
        if line == 0:
            return message
        if file_idx == 0:
            return f"{message} at position #{line}:{col}"
        return f"{message} at position {debug.file_paths[file_idx]}#{line}:{col}"

    return locate


class _IoHub:
    """M33 (docs/MAHC_FORMAT.md #6.4): blocking operations run on worker
    threads, which only ever report back through `done`; the scheduler
    settles their Promises on the VM's own thread. `pending` counts the
    operations started and not yet settled -- the program keeps running
    while any is. Standard input has one reader thread per run, so lines are
    handed out in the order `input` asked for them.

    M44: one hub per VM (the main VM and every job VM); the open-file and
    socket tables and the stdin reader belong to the run's ThreadRuntime and
    are shared by every VM, and only the main VM's hub (`owns_tables`) closes
    them. A job's hub starts with a copy of its submitter's environment."""

    def __init__(self, args=(), env=None, runtime=None, owns_tables=True, done=None):
        from .thread_runtime import HandleTables

        # M36 (std:process): the program's arguments, and its environment
        # table -- a snapshot of the process's environment (mah/process_natives.py).
        self.args = list(args)
        self.env = env if env is not None else snapshot_environment()
        # (promise, "line", the line or None at end of input) from the stdin
        # reader, or (promise, "value", a Mah value) from a job (M35), or (M44)
        # a completion from the thread runtime.
        self.done: queue.Queue = done if done is not None else queue.Queue()
        self.pending = 0
        self.runtime = runtime
        self.owns_tables = owns_tables
        self.tables = runtime.tables if runtime is not None else HandleTables()
        # M35 (std:fs): open files by id -- the run's handle table.
        self.files: dict = self.tables.files
        # M38 (std:socket): open sockets and listeners by id, numbered from 1
        # (mah/socket_natives.py). Closing removes the id at once.
        self.sockets: dict = self.tables.sockets
        self._own_stdin = None

    def submit(self, promise, job) -> None:
        """M35: run `job()` on a worker thread; its result (a Mah value
        built from plain data, never touching VM state) settles `promise`."""
        self.pending += 1
        done = self.done

        def run():
            done.put((promise, "value", job()))

        threading.Thread(target=run, daemon=True).start()

    def add_file(self, f) -> int:
        tables = self.tables
        with tables.lock:
            file_id = tables.next_file
            tables.next_file += 1
            self.files[file_id] = f
        return file_id

    def add_socket(self, entry) -> int:
        tables = self.tables
        with tables.lock:
            socket_id = tables.next_socket
            tables.next_socket += 1
            self.sockets[socket_id] = entry
        return socket_id

    def read_line(self, promise, operation="legacy_line", limit=0) -> None:
        self.pending += 1
        if self.runtime is not None:
            self.runtime.stdin.request(self.done, promise, operation, limit)
            return
        from .stdio import StdinReader

        if self._own_stdin is None:
            self._own_stdin = StdinReader()
        self._own_stdin.request(self.done, promise, operation, limit)

    def close(self) -> None:
        if self._own_stdin is not None:
            self._own_stdin.stop()
        if not self.owns_tables:
            return
        for f in list(self.files.values()):
            try:
                f.close()
            except OSError:
                pass
        self.files.clear()
        for entry in list(self.sockets.values()):
            try:
                entry.sock.close()
            except OSError:
                pass
        self.sockets.clear()


def _execute(linked: LinkedProgram, test_slot: int | None = None, deadline: float | None = None, args=()):
    from .thread_runtime import ThreadRuntime, VmThreads

    rt = ThreadRuntime(linked, args)
    io = _IoHub(args, runtime=rt)
    rt.root_done = io.done
    vt = VmThreads(rt, 0, io, None)
    rt.vms[0] = vt  # the main VM is live for the whole run (docs/_archive/contracts/M44_threads.md #6.10)
    try:
        return _execute_with(linked, io, test_slot, deadline, vt)
    finally:
        try:
            vt.out.flush()
            vt.err.flush()
        finally:
            rt.shutdown()
            io.close()


def run_job(linked: LinkedProgram, rt, pool, job, vt):
    """M44 (docs/_archive/contracts/M44_threads.md #6.5): run one job in a fresh job
    VM on the calling (worker) thread; `(ok, copied value)`."""
    io = _IoHub(rt.args, env=job.env, runtime=rt, owns_tables=False, done=vt.done)
    vt.io = io
    try:
        result = _execute_with(linked, io, None, None, vt, job)
        vt.out.flush()
        vt.err.flush()
        return result
    finally:
        rt.forget_vm(vt)
        io.close()


def _execute_with(
    linked: LinkedProgram, io: _IoHub, test_slot: int | None, deadline: float | None, threads, job=None
):
    """Run a linked program. M28: with `test_slot`, run the test whose
    closure the top-level code stored in that main-frame slot, afterwards,
    and return its `TestOutcome`; `deadline` (a `time.monotonic()` value)
    stops it with `_Timeout`. M44: `threads` is this VM's `VmThreads`; with
    `job`, this is a job VM (docs/_archive/contracts/M44_threads.md #6.5) that runs
    the job instead of the program and returns `(ok, copied value)`."""
    from .thread_runtime import (
        NOT_SENDABLE_MESSAGE,
        Abandoned,
        Job,
        NotSendable,
        STUCK_MESSAGE,
        JOB_STUCK_MESSAGE,
        copy_value,
        copy_values,
        thread_error,
    )

    rt = threads.rt
    code = linked.code

    def wait_check() -> None:
        # M45: run while blocked in an exclusivity wait (#6.9)
        if deadline is not None and time.monotonic() > deadline:
            raise _Timeout()
        if rt.active:
            threads.poll()

    threads.wait_check = wait_check
    locate = _locate_factory(linked.debug)
    return_register = NONE_VALUE
    timers: list = []  # heap of (wake_time, seq, promise)
    timer_seq = itertools.count()

    # method_table: (type_name, method_name) -> {"inherent": target_or_None,
    # "traits": {trait_name: target}}; target = (fn, is_method), fn either a
    # Closure (a Mah-code method, via `defmethod`) or a plain Python
    # callable (a native system-trait method) -- see docs/MAHC_FORMAT.md
    # #6.7. Every built-in type natively implements Printable.to_string.
    method_table: dict = {}
    for builtin_type in BUILTIN_TYPE_NAMES:
        method_table.setdefault((builtin_type, "to_string"), {"inherent": None, "traits": {}})["traits"][
            "Printable"
        ] = (NativeMethod(0, lambda v: to_str(v)), True)
    # M17: native INHERENT methods (docs/MAHC_FORMAT.md #6.7) -- unlike
    # to_string above, these have no trait behind them at all.
    method_table.setdefault(("String", "len"), {"inherent": None, "traits": {}})["inherent"] = (
        NativeMethod(0, lambda s: Decimal(len(s))),
        True,
    )
    method_table.setdefault(("String", "char_at"), {"inherent": None, "traits": {}})["inherent"] = (
        NativeMethod(1, lambda s, i: _string_char_at(s, i)),
        True,
    )
    # M29 (1.6): the String methods and `Vector.join` (docs/STDLIB.md,
    # mah/string_methods.py -- every rule is defined there).
    for method_name, native in {
        "split": NativeMethod(0, string_methods.split, (("sep", NONE_VALUE), ("limit", NONE_VALUE))),
        "trim": NativeMethod(0, string_methods.trim),
        "trim_start": NativeMethod(0, string_methods.trim_start),
        "trim_end": NativeMethod(0, string_methods.trim_end),
        "pad_start": NativeMethod(1, string_methods.pad_start, (("fill", " "),)),
        "pad_end": NativeMethod(1, string_methods.pad_end, (("fill", " "),)),
        "replace": NativeMethod(2, string_methods.replace),
        "replace_all": NativeMethod(2, string_methods.replace_all),
        "starts_with": NativeMethod(1, string_methods.starts_with),
        "ends_with": NativeMethod(1, string_methods.ends_with),
        "contains": NativeMethod(1, string_methods.contains),
        "index_of": NativeMethod(1, string_methods.index_of),
        "repeat": NativeMethod(1, string_methods.repeat),
        "to_upper": NativeMethod(0, string_methods.to_upper),
        "to_lower": NativeMethod(0, string_methods.to_lower),
        "lines": NativeMethod(0, string_methods.lines),
        "parse_number": NativeMethod(0, string_methods.parse_number),
    }.items():
        method_table.setdefault(("String", method_name), {"inherent": None, "traits": {}})["inherent"] = (native, True)
    method_table.setdefault(("Vector", "join"), {"inherent": None, "traits": {}})["inherent"] = (
        NativeMethod(0, lambda v, sep: string_methods.join(v, sep, to_str), (("sep", ""),)),
        True,
    )
    method_table.setdefault(("Function", "arity"), {"inherent": None, "traits": {}})["inherent"] = (
        NativeMethod(0, lambda fn: Decimal(fn.param_count)),
        True,
    )
    # M19 (1.3): Vector/Map native inherent methods and their native
    # Index/IndexAssign impls.
    for (type_name, method_name), native in {
        ("Vector", "len"): NativeMethod(0, lambda v: Decimal(len(v.items))),
        ("Vector", "push"): NativeMethod(1, _vector_push),
        ("Vector", "pop"): NativeMethod(0, _vector_pop),
        ("Vector", "push_start"): NativeMethod(1, _vector_push_start),
        ("Vector", "pop_start"): NativeMethod(0, _vector_pop_start),
        ("Vector", "copy"): NativeMethod(0, _collection_copy, (("deep", False),)),
        ("Map", "len"): NativeMethod(0, lambda m: Decimal(len(m.entries))),
        ("Map", "keys"): NativeMethod(0, lambda m: VectorValue([k for k, _v in m.entries.values()])),
        ("Map", "values"): NativeMethod(0, lambda m: VectorValue([v for _k, v in m.entries.values()])),
        ("Map", "has"): NativeMethod(1, lambda m, key: _map_key_of(key) in m.entries),
        ("Map", "remove"): NativeMethod(1, _map_remove),
        ("Map", "copy"): NativeMethod(0, _collection_copy, (("deep", False),)),
    }.items():
        method_table.setdefault((type_name, method_name), {"inherent": None, "traits": {}})["inherent"] = (
            native,
            True,
        )
    # M37 (1.17): Bytes and `String.to_bytes` (mah/bytes_methods.py).
    for (type_name, method_name), native in {
        ("String", "to_bytes"): NativeMethod(0, bytes_methods.string_to_bytes),
        ("Bytes", "len"): NativeMethod(0, bytes_methods.length),
        ("Bytes", "push"): NativeMethod(1, bytes_methods.push),
        ("Bytes", "pop"): NativeMethod(0, bytes_methods.pop),
        ("Bytes", "extend"): NativeMethod(1, bytes_methods.extend),
        ("Bytes", "copy"): NativeMethod(0, bytes_methods.copy),
        ("Bytes", "to_vector"): NativeMethod(0, bytes_methods.to_vector),
        ("Bytes", "to_text"): NativeMethod(0, bytes_methods.to_text),
        ("Bytes", "to_text_lossy"): NativeMethod(0, bytes_methods.to_text_lossy),
        ("Bytes", "to_hex"): NativeMethod(0, bytes_methods.to_hex),
        ("Bytes", "to_base64"): NativeMethod(0, bytes_methods.to_base64),
        ("Bytes", "index_of"): NativeMethod(1, bytes_methods.index_of),
    }.items():
        method_table.setdefault((type_name, method_name), {"inherent": None, "traits": {}})["inherent"] = (
            native,
            True,
        )
    method_table.setdefault(("String", "index"), {"inherent": None, "traits": {}})["traits"]["Index"] = (
        NativeMethod(1, _string_index),
        True,
    )
    for type_name, index, index_assign in (
        ("Vector", _vector_index, _vector_index_assign),
        ("Map", _map_index, _map_index_assign),
        ("Bytes", bytes_methods.index, bytes_methods.index_assign),
    ):
        method_table.setdefault((type_name, "index"), {"inherent": None, "traits": {}})["traits"]["Index"] = (
            NativeMethod(1, index),
            True,
        )
        method_table.setdefault((type_name, "index_assign"), {"inherent": None, "traits": {}})["traits"][
            "IndexAssign"
        ] = (NativeMethod(2, index_assign), True)

    ctx = NativeContext(
        to_string=lambda v: to_str(v),
        schedule_timer=lambda secs, p: schedule_timer(secs, p),
        read_line=lambda p: io.read_line(p),
        cancel_timer=lambda p: cancel_timer(p),
        io=io,
        reflect=ReflectData(linked, method_table),
        started=rt.started,
        thread=threads,
        current_task=lambda: stepping[-1],
    )
    out = threads.out

    def make_job(closure: Closure, values: list):
        """docs/_archive/contracts/M44_threads.md #2.3 steps 2-3: bind the arguments
        here, then copy what the job needs (#4.1). May raise NotSendable."""
        label = f"'{closure.name}'" if closure.name else "function"
        bound = _bind_params(closure.param_count, closure.params, values, [], label, closure.rest)
        methods = []
        for (type_name, method_name), entry in method_table.items():
            inherent = entry["inherent"]
            if inherent is not None and isinstance(inherent[0], Closure):
                methods.append((type_name, method_name, None, inherent[0], inherent[1]))
            for trait, target in entry["traits"].items():
                if isinstance(target[0], Closure):
                    methods.append((type_name, method_name, trait, target[0], target[1]))
        reflect = ctx.reflect
        decorators = list(reflect.decorators.items())
        hook_types = list(reflect.hook_types.items())
        hook_params = list(reflect.hook_params.items())
        roots = [(v, True) for v in bound]
        roots.append((closure, False))
        roots.extend((m[3], False) for m in methods)
        roots.extend((v, False) for _k, v in decorators)
        roots.extend((v, False) for _k, v in hook_types)
        roots.extend((v, False) for _k, v in hook_params)
        copies = copy_values(roots)
        n = len(bound)
        callee = copies[n]
        i = n + 1
        copied_methods = []
        for m in methods:
            copied_methods.append((m[0], m[1], m[2], copies[i], m[4]))
            i += 1
        copied_decorators = {}
        for k, _v in decorators:
            copied_decorators[k] = copies[i]
            i += 1
        copied_hook_types = {}
        for k, _v in hook_types:
            copied_hook_types[k] = copies[i]
            i += 1
        copied_hook_params = {}
        for k, _v in hook_params:
            copied_hook_params[k] = copies[i]
            i += 1
        return Job(
            callee,
            copies[:n],
            copied_methods,
            copied_decorators,
            copied_hook_types,
            copied_hook_params,
            fn_items[0],
            dict(io.env),
        )

    threads.make_job = make_job

    def enter_closure(task: Task, closure: Closure, arg_values: list) -> None:
        new_frame = Frame(slots=[NONE_VALUE] * closure.slot_count, static_parent=closure.defining_frame)
        for i, v in enumerate(arg_values):
            new_frame.slots[i] = v
        task.return_stack.append((task.pc, task.current_frame))
        task.current_frame = new_frame
        task.pc = closure.code_address

    # M41c: whether any function-item impl (`impl Tr for somefn`, method-table
    # type `fn#<index>`) was registered -- until then, function dispatch skips
    # the identity lookup entirely.
    fn_items = [False]

    def pick_target(entry, name: str, trait: str | None, tname: str):
        if entry is None:
            return None
        if trait is not None:
            return entry["traits"].get(trait)
        if entry["inherent"] is not None:
            return entry["inherent"]
        if len(entry["traits"]) == 1:
            return next(iter(entry["traits"].values()))
        if len(entry["traits"]) > 1:
            raise MahRuntimeError(
                f"Method '{name}' on '{tname}' is ambiguous: provided by traits "
                f"{sorted(entry['traits'])}; call it as 'Trait.{name}(value, ...)'",
                kind="NoSuchMethod",
            )
        return None

    def find_method(recv, name: str, trait: str | None):
        tname = type_name_of(recv)
        target = None
        if fn_items[0] and isinstance(recv, Closure):
            # M41c: a function's item type (its identity's `fn#<index>`) first
            target = pick_target(method_table.get((f"fn#{recv.identity}", name)), name, trait, tname)
        if target is None:
            target = pick_target(method_table.get((tname, name)), name, trait, tname)
        if trait is None and (target is None or not target[1]):
            if isinstance(recv, (StructInstance, EnumInstance)) and name in recv.fields:
                value = recv.fields[name]
                if not isinstance(value, Closure):
                    raise MahRuntimeError(
                        f"Field '{name}' of '{tname}' is not a function (it holds a {type_name_of(value)})",
                        kind="NoSuchMethod",
                    )
                return value, False
        if target is None:
            if trait is not None:
                raise MahRuntimeError(
                    f"'{tname}' does not implement trait '{trait}' (no method '{name}')", kind="NoSuchMethod"
                )
            raise MahRuntimeError(f"'{tname}' has no method '{name}'", kind="NoSuchMethod")
        fn, is_method = target
        if not is_method:
            raise MahRuntimeError(
                f"'{name}' is a static function of '{tname}', not a method; call it as '{tname}.{name}(...)'",
                kind="NoSuchMethod",
            )
        return fn, True

    def spawn_detached(closure: Closure, arg_values: list):
        new_frame = Frame(slots=[NONE_VALUE] * closure.slot_count, static_parent=closure.defining_frame)
        for i, v in enumerate(arg_values):
            new_frame.slots[i] = v
        promise = PromiseInstance()
        new_task = Task(pc=closure.code_address, current_frame=new_frame, watching_promise=promise)
        promise.producer = ("task", new_task.id)  # M44: the wait-for graph's await edge
        drive(new_task)
        return promise

    def invoke_sync(closure: Closure, arg_values: list, label: str):
        call_label = f"'{closure.name}'" if closure.name else "function"
        bound = _bind_params(closure.param_count, closure.params, arg_values, [], call_label, closure.rest)
        frame = Frame(slots=[NONE_VALUE] * closure.slot_count, static_parent=closure.defining_frame)
        for i, v in enumerate(bound):
            frame.slots[i] = v
        sub_task = Task(pc=closure.code_address, current_frame=frame)
        if stepping:
            # M44/M45: an implicit runtime call belongs to its caller's task
            # (the same identity and transaction, docs/_archive/contracts/M45_atomic.md
            # #6.2).
            sub_task.id = stepping[-1].id
            sub_task.tx = stepping[-1].tx
        sub_task.implicit = label
        status, value = step_task(sub_task)
        if status == "suspended":
            raise MahRuntimeError(
                f"'{label}' cannot suspend (it awaited a pending Promise) when called implicitly by the runtime"
            )
        if status == "failed":
            # M25 (docs/MAHC_FORMAT.md #4.6): the sub-task's error is thrown
            # in the CALLING task, at the instruction that invoked it, so
            # it can be caught there -- the enclosing `step_task`'s own
            # `except MahThrow` does exactly that.
            raise MahThrow(value)
        return value

    formatting_path: set[int] = set()

    def display_size(text, limit):
        size = len(text.encode("utf-8")) if len(text) <= limit else len(text)
        if size > limit:
            raise MahRuntimeError("Display exceeds 1048576 UTF-8 bytes", kind="ArgumentError")
        return size

    def to_str(val, limit=1 << 20) -> str:
        # Only structural values can recursively contain themselves. Track
        # the active path (not every object seen during the top-level call),
        # so shared acyclic children still format normally at each occurrence.
        composite = isinstance(val, (EnumInstance, StructInstance, VectorValue, MapValue))
        identity = id(val)
        if composite and identity in formatting_path:
            return "<cycle>"
        if composite:
            if len(formatting_path) >= 64:
                raise MahRuntimeError("Display exceeds 64 nested values", kind="ArgumentError")
            formatting_path.add(identity)
        try:
            entry = method_table.get((type_name_of(val), "to_string"))
            target = entry["traits"].get("Printable") if entry else None
            if target is not None and isinstance(target[0], Closure):
                result = invoke_sync(target[0], [val], "to_string")
                if not isinstance(result, str):
                    raise MahRuntimeError(
                        f"Printable.to_string for '{type_name_of(val)}' must return a String, got "
                        f"{type_name_of(result)}",
                        kind="TypeMismatch",
                    )
                return result
            if not composite:
                return _format_value(val, to_str)

            # Charge each child before visiting its siblings. A small graph
            # of shared values can otherwise expand exponentially.
            remaining = limit
            first = True

            def render_child(child):
                nonlocal remaining, first
                if not first:
                    remaining -= 2  # Every pair of children has a separator.
                first = False
                text = to_str(child, remaining)
                remaining -= display_size(text, remaining)
                return text

            text = _format_value(val, render_child)
            display_size(text, limit)
            return text
        finally:
            if composite:
                formatting_path.remove(identity)

    def schedule_timer(delay_seconds: float, promise: PromiseInstance) -> None:
        heapq.heappush(timers, (time.monotonic() + delay_seconds, next(timer_seq), promise))

    def cancel_timer(promise: PromiseInstance) -> bool:
        """M34: drop `promise`'s pending timer, if it has one."""
        kept = [entry for entry in timers if entry[2] is not promise]
        if len(kept) == len(timers):
            return False
        timers[:] = kept
        heapq.heapify(timers)
        return True

    def drain_next_timer() -> bool:
        if not timers:
            return False
        wake_time, _seq, promise = heapq.heappop(timers)
        if deadline is not None and wake_time > deadline:
            time.sleep(max(0.0, deadline - time.monotonic()))
            raise _Timeout()
        remaining = wake_time - time.monotonic()
        if remaining > 0:
            out.flush(implicit=True)  # M44: a flush point
            time.sleep(remaining)
        promise.resolve(NONE_VALUE)
        return True

    def settle_io(item) -> None:
        promise, what, payload = item
        if what == "value" or what == "line":
            io.pending -= 1
            if what == "value":
                promise.resolve(payload)
            elif payload is None:
                promise.fail(StructInstance("EndOfInput", {}))
            else:
                promise.resolve(payload)
            return
        # M44 (docs/_archive/contracts/M44_threads.md #6.2): thread-runtime completions.
        if what == "stuck":
            for waiting in rt.take_stuck(threads):
                waiting.fail(thread_error("stuck", STUCK_MESSAGE))
            return
        if what == "abandon":
            raise Abandoned()
        if what == "exit":
            raise ProgramExit(payload)
        entry = threads.take_wait(promise)
        if entry is None:
            return  # the wait already failed (stuck): dropped
        if what == "job":
            ok, value = payload
            if promise.variant != "Pending":
                return  # settled early by hand
            if ok:
                promise.resolve(value)
            else:
                promise.fail(value)
                failed_promises.append(promise)
        elif what == "settle":
            ok, value = payload
            if ok:
                promise.resolve(value)
            else:
                promise.fail(value)
        elif what == "sem":
            promise.resolve(NONE_VALUE)
        elif what == "recv":
            promise.resolve(payload[1])

    def next_event() -> bool:
        """M33: handle the next event -- a finished I/O operation, or else
        the next timer, whichever comes first -- waiting for it if need be.
        False when there's nothing left that could happen."""
        if rt.active:
            threads.poll()
        try:
            settle_io(io.done.get_nowait())
            return True
        except queue.Empty:
            pass
        if not io.pending:
            return drain_next_timer()
        out.flush(implicit=True)
        wait = None if not timers else max(0.0, timers[0][0] - time.monotonic())
        if wait is None and threads.internal:
            rt.about_to_block(threads)
        if deadline is not None:
            left = max(0.0, deadline - time.monotonic())
            if wait is None or left < wait:
                try:
                    settle_io(io.done.get(timeout=left))
                    return True
                except queue.Empty:
                    raise _Timeout() from None
        try:
            settle_io(io.done.get(timeout=wait))
            return True
        except queue.Empty:
            return drain_next_timer()

    def _op_add(a, b):
        if isinstance(a, str) or isinstance(b, str):
            return to_str(a) + to_str(b)
        if _is_number(a) and _is_number(b):
            return a + b
        if isinstance(a, BytesValue) and isinstance(b, BytesValue):
            return bytes_methods.concat(a, b)  # M37
        raise MahRuntimeError(f"Cannot apply '+' to {type_name_of(a)} and {type_name_of(b)}", kind="TypeMismatch")

    def _op_mul(a, b):
        if _is_number(a) and _is_number(b):
            return a * b
        if isinstance(a, str) and _is_number(b) and b == b.to_integral_value():
            n = int(b)
            return a * n if n > 0 else ""
        if isinstance(b, str) and _is_number(a) and a == a.to_integral_value():
            n = int(a)
            return b * n if n > 0 else ""
        raise MahRuntimeError(f"Cannot apply '*' to {type_name_of(a)} and {type_name_of(b)}", kind="TypeMismatch")

    def _numeric_binop(op: str, a, b):
        if not (_is_number(a) and _is_number(b)):
            raise MahRuntimeError(
                f"Cannot apply '{_BINOP_SYMBOLS[op]}' to {type_name_of(a)} and {type_name_of(b)}",
                kind="TypeMismatch",
            )
        if op == "sub":
            return a - b
        if op == "div":
            if b == 0:
                raise MahRuntimeError("Division by zero", kind="DivisionByZero")
            return a / b
        if op == "idiv":
            if b == 0:
                raise MahRuntimeError("Division by zero", kind="DivisionByZero")
            return a // b
        if op == "mod":
            if b == 0:
                raise MahRuntimeError("Division by zero", kind="DivisionByZero")
            return a % b
        if op == "pow":
            if a == 0 and b == 0:
                raise MahRuntimeError("Undefined operation: 0 ** 0", kind="Internal")
            if a == 0 and b < 0:
                # `decimal` would return Infinity here (untrapped), which
                # Mah has no representation for
                raise MahRuntimeError("Division by zero", kind="DivisionByZero")
            if a < 0 and b != b.to_integral_value():
                raise MahRuntimeError("Cannot raise a negative Number to a fractional power", kind="Internal")
            return a**b
        raise AssertionError(op)

    def _compare(op: str, a, b):
        if (_is_number(a) and _is_number(b)) or (isinstance(a, str) and isinstance(b, str)):
            if op == "lt":
                return a < b
            if op == "gt":
                return a > b
            if op == "le":
                return a <= b
            return a >= b  # "ge"
        raise MahRuntimeError(
            f"Cannot compare {type_name_of(a)} and {type_name_of(b)} with '{_BINOP_SYMBOLS[op]}'", kind="TypeMismatch"
        )

    def find_handler(pc: int):
        """M25 (docs/MAHC_FORMAT.md #4.4): the first handler entry (in
        section order -- innermost first) whose `[start, end)` range
        contains `pc`, or `None`. A linear scan is fine (no performance
        work on handler lookup is in scope for M25)."""
        for start, end, handler, slot in linked.handlers:
            if start <= pc < end:
                return handler, slot
        return None

    def unwind(task: Task, value, pc: int) -> bool:
        """docs/MAHC_FORMAT.md #4.4's throw/unwind algorithm. `pc` is the
        instruction that's throwing `value` (in `task`'s CURRENT frame --
        the caller is responsible for `task.current_frame` already being
        the right one when this is first called). Returns `True` (a
        handler was found; `task.pc`/`task.current_frame` are already set
        to resume there) or `False` (uncaught in `task`: its return stack
        ran out with no handler covering any frame)."""
        if isinstance(value, (StructInstance, EnumInstance)) and value.thrown_at is None:
            value.thrown_at = pc
            # M28: where it was thrown, then each enclosing call site.
            value.backtrace = [pc] + [ret_pc - 1 for ret_pc, _frame in reversed(task.return_stack)]
        while True:
            found = find_handler(pc)
            if found is not None:
                handler, slot = found
                _write(task.current_frame, (0, slot), value)
                task.pc = handler
                return True
            if not task.return_stack:
                return False
            pc, task.current_frame = task.return_stack.pop()
            pc -= 1  # the call instruction that's still unwinding

    def _implements_error(v) -> bool:
        """docs/MAHC_FORMAT.md #4.6's `throw` opcode: whether `v`'s type has
        an `Error`-trait target for method `message` in the method table.
        A `RuntimeError` always does: it's built in, and its `Error` impl
        lives in the prelude, which a program without `try`/`throw` doesn't
        include -- yet an implicit defer handler still re-throws it."""
        if type_name_of(v) == "RuntimeError":
            return True
        entry = method_table.get((type_name_of(v), "message"))
        return entry is not None and entry["traits"].get("Error") is not None

    def _matches_type(val, type_info) -> bool:
        """`matchtype` (docs/MAHC_FORMAT.md #6.3): any variant matches, for
        an enum -- so this is exactly the same "instance of this type"
        check `matchstruct`/`matchenum` already do, minus the variant
        check."""
        if type_info.kind == 0:
            return isinstance(val, StructInstance) and val.type_name == type_info.name
        return isinstance(val, EnumInstance) and val.type_name == type_info.name

    def _uncaught_message(value) -> str | None:
        """docs/MAHC_FORMAT.md #4.6: the `<m>` in `Uncaught T: <m>` -- call
        `value`'s `Error.message` synchronously; fall back to
        `to_str(value)` if that throws, suspends, or returns a non-String;
        `None` (caller falls back to the bare `Uncaught T`) if that fails
        too."""
        entry = method_table.get((type_name_of(value), "message"))
        target = entry["traits"].get("Error") if entry else None
        if target is not None and isinstance(target[0], Closure):
            try:
                result = invoke_sync(target[0], [value], "message")
            except Exception:  # noqa: BLE001 -- any failure falls back to to_string
                result = None
            if isinstance(result, str):
                return result
        try:
            return to_str(value)
        except Exception:  # noqa: BLE001
            return None

    def uncaught_report(value) -> str:
        """docs/MAHC_FORMAT.md #4.6's uncaught-error report text: a
        `RuntimeError` value's own `message` field, or `Uncaught T: <m>`
        for any other error type -- located at `thrown_at`, exactly like
        an ordinary runtime error's `at position ...` suffix (none in a
        release build, via `locate`)."""
        if isinstance(value, EnumInstance) and value.type_name == "RuntimeError":
            base = value.fields.get("message", "")
        else:
            tname = type_name_of(value)
            m = _uncaught_message(value)
            base = f"Uncaught {display_name(tname)}" if m is None else f"Uncaught {display_name(tname)}: {m}"
        pc = report_pc(value)
        return base if pc is None else locate(pc, base)

    def report_pc(value):
        """M29: where to locate an uncaught error -- its throw site, unless
        that's in the prelude (`"x".to_number()` throws from there) or (M30)
        a standard library module (`json.parse`), in which case the
        innermost enclosing call outside them, from the backtrace."""
        pc = getattr(value, "thrown_at", None)
        debug = linked.debug
        if pc is None or debug is None:
            return pc
        for candidate in getattr(value, "backtrace", None) or [pc]:
            idx = bisect.bisect_right(debug.pcs, candidate) - 1
            if idx < 0 or not _is_library_path(debug.file_paths[debug.runs[idx][0]]):
                return candidate
        return pc

    def step_task(task: Task, pending=None):
        """Advance `task` until it finishes (`("done", value)`), genuinely
        suspends (`("suspended", None)`, having already arranged for
        `drive` to be called again once whatever it awaited resolves), or
        fails with an error uncaught anywhere in `task` (`("failed",
        value)` -- docs/MAHC_FORMAT.md #4.6). Reentrant: `invoke_sync`/
        `spawn_detached` call this again, for a brand new `Task`, while an
        outer call is still on the Python stack.

        M25: `pending=(value, pc)` resumes a task that suspended awaiting a
        Promise which has since failed -- unwind with it before the normal
        fetch-execute loop even starts (the await instruction's own "throw"
        never actually re-executes).

        Every runtime error (a `MahRuntimeError` from any raise site, an
        explicit `throw` via `MahThrow`, or any other Python exception --
        treated as `RuntimeError.Internal`, wrapping a host-language
        failure) is turned into a `RuntimeError` value (or, for `MahThrow`,
        the thrown Mah value itself) and unwound within `task` exactly like
        docs/MAHC_FORMAT.md #4.4 describes; only when `task`'s own return
        stack runs out with no handler found does this function return
        `("failed", value)` rather than looping again -- the caller
        (`drive`) decides what an uncaught failure means for that task (the
        main task: fatal; a detached task: fail its Promise)."""
        stepping.append(task)
        try:
            result = _step_task(task, pending)
        finally:
            stepping.pop()
        tx = task.tx
        if tx is not None and tx.owner is task and result[0] != "suspended":
            # M45 safety net (#6.3): a task never ends inside its transaction
            rt.end_attempt(tx)
            task.tx = None
        return result

    def restart_tx(task: Task, kind: str):
        """M45 #6.4: abandon the attempt of `task`'s transaction -- back to
        its outermost `atomicbegin`; a `retry` then waits for a change of
        what the attempt read. None: keep stepping; else the step result."""
        tx = task.tx
        pc, frame, rs, ds = tx.restart
        task.pc = pc
        task.current_frame = frame
        del task.return_stack[rs:]
        del task.defer_stack[ds:]
        rt.end_attempt(tx)
        if kind == "conflict":
            rt.count_conflict()
            tx.attempts += 1
            tx.depth = 0
            tx.reads = {}
            tx.entries = {}
            tx.irrevocable = False
            return None
        reads = tx.reads
        task.tx = None
        promise = rt.retry_wait(threads, reads)
        if promise is None:
            return None

        def _resume(ok, value, task=task, pc=pc):
            if ok:
                task.pc = pc
                drive(task)
            else:
                drive(task, pending=(value, pc))

        promise.callbacks.append(_resume)
        return "suspended", None

    def _step_task(task: Task, pending=None):
        nonlocal return_register
        if pending is not None:
            value, pc = pending
            if not unwind(task, value, pc):
                return "failed", value
        steps = 0
        while True:
            steps += 1
            if steps & 0xFFF == 0:
                if deadline is not None and time.monotonic() > deadline:
                    raise _Timeout()
                if rt.active:
                    threads.poll()
            current_pc = task.pc
            instr = code[current_pc]
            task.pc = current_pc + 1
            try:
                result = _exec(task, instr)
            except TxRestart as signal:
                # M45: a conflict or `retry` -- only the transaction's owner
                # restarts it; an implicit call's sub-task passes it up.
                if task.tx is None or task.tx.owner is not task:
                    raise
                outcome = restart_tx(task, signal.kind)
                if outcome is not None:
                    return outcome
                continue
            except MahThrow as thrown:
                if not unwind(task, thrown.value, current_pc):
                    return "failed", thrown.value
                continue
            except MahRuntimeError as exc:
                if exc.located:
                    # A fatal, already-reported error bubbling out (see
                    # `drive`) -- never caught/unwound, just re-raised
                    # untouched past this step loop too.
                    raise
                value = EnumInstance("RuntimeError", exc.kind, {"message": str(exc)})
                if not unwind(task, value, current_pc):
                    return "failed", value
                continue
            except DecimalException as exc:
                if isinstance(exc, DivisionByZero):
                    kind, message = "DivisionByZero", "Division by zero"
                elif isinstance(exc, Overflow):
                    kind, message = "Internal", "Numeric overflow"
                elif isinstance(exc, DivisionImpossible):
                    kind, message = "Internal", "Numeric operation exceeds the supported precision"
                elif isinstance(exc, InvalidOperation):
                    kind, message = "Internal", "Invalid numeric operation"
                else:
                    kind, message = "Internal", "Numeric operation failed"
                value = EnumInstance("RuntimeError", kind, {"message": message})
                if not unwind(task, value, current_pc):
                    return "failed", value
                continue
            except Exception as exc:  # noqa: BLE001 -- wrap any non-Mah Python exception too
                value = EnumInstance("RuntimeError", "Internal", {"message": str(exc)})
                if not unwind(task, value, current_pc):
                    return "failed", value
                continue
            if result is not None:
                return result

    def _exec(task: Task, instr):
        frame = task.current_frame
        nonlocal return_register
        match instr:
            case ("halt",):
                return "done", NONE_VALUE
            case ("move", src, dest):
                _write(frame, dest, _read(frame, src))
            case ("loadk", value, dest):
                _write(frame, dest, value)
            case ("jmp", target):
                task.pc = target
            case ("jmpf", cond, target):
                if not truthy(_read(frame, cond)):
                    task.pc = target
            case ("add", a_addr, b_addr, dest):
                _write(frame, dest, _op_add(_read(frame, a_addr), _read(frame, b_addr)))
            case ("mul", a_addr, b_addr, dest):
                _write(frame, dest, _op_mul(_read(frame, a_addr), _read(frame, b_addr)))
            case ("sub" | "div" | "idiv" | "mod" | "pow" as op, a_addr, b_addr, dest):
                _write(frame, dest, _numeric_binop(op, _read(frame, a_addr), _read(frame, b_addr)))
            case ("eq", a_addr, b_addr, dest):
                _write(frame, dest, _values_equal(_read(frame, a_addr), _read(frame, b_addr)))
            case ("neq", a_addr, b_addr, dest):
                _write(frame, dest, not _values_equal(_read(frame, a_addr), _read(frame, b_addr)))
            case ("lt" | "gt" | "le" | "ge" as op, a_addr, b_addr, dest):
                _write(frame, dest, _compare(op, _read(frame, a_addr), _read(frame, b_addr)))
            case ("and", a_addr, b_addr, dest):
                _write(frame, dest, bool(truthy(_read(frame, a_addr)) and truthy(_read(frame, b_addr))))
            case ("or", a_addr, b_addr, dest):
                _write(frame, dest, bool(truthy(_read(frame, a_addr)) or truthy(_read(frame, b_addr))))
            case ("neg", a_addr, dest):
                v = _read(frame, a_addr)
                if not _is_number(v):
                    raise MahRuntimeError(f"Cannot negate {type_name_of(v)}", kind="TypeMismatch")
                _write(frame, dest, v.copy_negate() if isinstance(v, Decimal) else -v)
            case ("not", a_addr, dest):
                _write(frame, dest, bool(not truthy(_read(frame, a_addr))))
            case ("closure", function_info, dest):
                _write(
                    frame,
                    dest,
                    Closure(
                        function_info.entry,
                        frame,
                        function_info.slot_count,
                        function_info.param_count,
                        function_info.name,
                        function_info.params,
                        function_info.index,
                        function_info.rest,
                    ),
                )
            case ("call", callee_addr, arg_addrs):
                closure = _read(frame, callee_addr)
                if not isinstance(closure, Closure):
                    raise MahRuntimeError(f"Tried to call a non-function value ({type_name_of(closure)})", kind="TypeMismatch")
                label = f"'{closure.name}'" if closure.name else "function"
                values = [_read(frame, a) for a in arg_addrs]
                bound = _bind_params(closure.param_count, closure.params, values, [], label, closure.rest)
                enter_closure(task, closure, bound)
            case ("callkw", callee_addr, arg_addrs, kwnames):
                closure = _read(frame, callee_addr)
                if not isinstance(closure, Closure):
                    raise MahRuntimeError(f"Tried to call a non-function value ({type_name_of(closure)})", kind="TypeMismatch")
                label = f"'{closure.name}'" if closure.name else "function"
                npos = len(arg_addrs) - len(kwnames)
                values = [_read(frame, a) for a in arg_addrs[:npos]]
                kwargs = [(kwnames[j], _read(frame, arg_addrs[npos + j])) for j in range(len(kwnames))]
                bound = _bind_params(closure.param_count, closure.params, values, kwargs, label, closure.rest)
                enter_closure(task, closure, bound)
            case ("callspread", callee_addr, vec_addr, map_addr):
                closure = _read(frame, callee_addr)
                if not isinstance(closure, Closure):
                    raise MahRuntimeError(f"Tried to call a non-function value ({type_name_of(closure)})", kind="TypeMismatch")
                label = f"'{closure.name}'" if closure.name else "function"
                values = list(_read(frame, vec_addr).items)
                kwargs = [(k, v) for k, v in _read(frame, map_addr).entries.values()]
                bound = _bind_params(closure.param_count, closure.params, values, kwargs, label, closure.rest)
                enter_closure(task, closure, bound)
            case ("spread", target_addr, source_addr, keyword):
                _spread(_read(frame, target_addr), _read(frame, source_addr), keyword)
            case ("decorate", kind, x, y, value_addrs):
                # M41b: store the decorators of one target (docs/MAHC_FORMAT.md #6.10)
                key = (kind, x, y if kind in (1, 3, 4) else 0)
                table = ctx.reflect.decorators
                if key in table:
                    raise MahRuntimeError(
                        f"decorate: the target (kind {kind}, {x}, {y}) is decorated twice", kind="Internal"
                    )
                table[key] = VectorValue([_read(frame, a) for a in value_addrs])
            case ("paramhooks", fn_index, param_index, dest):
                # M41c: the WrapParam hooks `hooks.set_param` stored for this parameter
                _write(frame, dest, ctx.reflect.hook_params.get((fn_index, param_index), NONE_VALUE))
            case ("loadtype", type_value, dest):
                _write(frame, dest, type_value)
            case ("jmpset", param_addr, target):
                if _read(frame, param_addr) is not ABSENT:
                    task.pc = target
            case ("ret", value_addr):
                return_register = _read(frame, value_addr)
                if not task.return_stack:
                    return "done", return_register
                task.pc, task.current_frame = task.return_stack.pop()
            case ("retval", dest):
                _write(frame, dest, return_register)
            case ("detach", callee_addr, arg_addrs, dest):
                if task.tx is not None:
                    raise in_atomic("detach")
                closure = _read(frame, callee_addr)
                if not isinstance(closure, Closure):
                    raise MahRuntimeError(f"Tried to detach a non-function value ({type_name_of(closure)})", kind="TypeMismatch")
                label = f"'{closure.name}'" if closure.name else "function"
                values = [_read(frame, a) for a in arg_addrs]
                bound = _bind_params(closure.param_count, closure.params, values, [], label, closure.rest)
                _write(frame, dest, spawn_detached(closure, bound))
            case ("detachkw", callee_addr, arg_addrs, kwnames, dest):
                if task.tx is not None:
                    raise in_atomic("detach")
                closure = _read(frame, callee_addr)
                if not isinstance(closure, Closure):
                    raise MahRuntimeError(f"Tried to detach a non-function value ({type_name_of(closure)})", kind="TypeMismatch")
                label = f"'{closure.name}'" if closure.name else "function"
                npos = len(arg_addrs) - len(kwnames)
                values = [_read(frame, a) for a in arg_addrs[:npos]]
                kwargs = [(kwnames[j], _read(frame, arg_addrs[npos + j])) for j in range(len(kwnames))]
                bound = _bind_params(closure.param_count, closure.params, values, kwargs, label, closure.rest)
                _write(frame, dest, spawn_detached(closure, bound))
            case ("await", promise_addr, dest):
                if task.tx is not None:
                    raise in_atomic(".await")
                value = _read(frame, promise_addr)
                if not isinstance(value, PromiseInstance):
                    raise MahRuntimeError(f"'.await' used on a non-Promise value ({type_name_of(value)})", kind="TypeMismatch")
                # M25 (docs/MAHC_FORMAT.md #4.6): observed regardless of
                # variant -- settled, still pending, or already failed.
                value.observed = True
                if value.variant == "Settled":
                    _write(frame, dest, value.fields["value"])
                elif value.variant == "Failed":
                    # Throw at the await instruction itself -- `current_pc`
                    # in the enclosing `step_task` is exactly that.
                    raise MahThrow(value.fields["error"])
                else:
                    if rt.tracking and value.producer is not None:
                        # M44: may throw `deadlock` here, or record the edge
                        rt.await_check(threads, task, value)
                    resume_pc = task.pc

                    def _resume(ok, resolved_value, task=task, dest=dest, resume_pc=resume_pc):
                        if task.awaits_edge:
                            rt.clear_await(threads, task)
                        if ok:
                            _write(task.current_frame, dest, resolved_value)
                            task.pc = resume_pc
                            drive(task)
                        else:
                            # M25: throw `resolved_value` (the error) at the
                            # await instruction (`resume_pc - 1`) in the
                            # task's own frame -- it's still current since
                            # nothing else ran in `task` while suspended.
                            drive(task, pending=(resolved_value, resume_pc - 1))

                    value.callbacks.append(_resume)
                    return "suspended", None
            case ("struct", type_info, values, dest):
                fields = {name: _read(frame, addr) for name, addr in zip(type_info.fields, values)}
                _write(frame, dest, StructInstance(type_info.name, fields))
            case ("enum", type_info, variant_idx, values, dest):
                variant_name, variant_fields = type_info.variants[variant_idx]
                if type_info.name == "Option" and variant_name == "none":
                    _write(frame, dest, NONE_VALUE)
                else:
                    fields = {name: _read(frame, addr) for name, addr in zip(variant_fields, values)}
                    _write(frame, dest, EnumInstance(type_info.name, variant_name, fields))
            case ("vector", item_addrs, dest):
                _write(frame, dest, VectorValue([_read(frame, a) for a in item_addrs]))
            case ("map", pair_addrs, dest):
                m = MapValue()
                for j in range(0, len(pair_addrs), 2):
                    _map_index_assign(m, _read(frame, pair_addrs[j]), _read(frame, pair_addrs[j + 1]))
                _write(frame, dest, m)
            case ("getfield", obj_addr, field_name, dest):
                obj = _read(frame, obj_addr)
                if not isinstance(obj, (StructInstance, EnumInstance)):
                    raise MahRuntimeError(f"Tried to access field '{field_name}' on a non-struct value ({type_name_of(obj)})", kind="TypeMismatch")
                if field_name not in obj.fields:
                    raise MahRuntimeError(f"'{obj.type_name}' has no field '{field_name}'", kind="NoSuchField")
                _write(frame, dest, obj.fields[field_name])
            case ("setfield", obj_addr, field_name, src_addr):
                obj = _read(frame, obj_addr)
                if not isinstance(obj, (StructInstance, EnumInstance)):
                    raise MahRuntimeError(f"Tried to access field '{field_name}' on a non-struct value ({type_name_of(obj)})", kind="TypeMismatch")
                if field_name not in obj.fields:
                    raise MahRuntimeError(f"'{obj.type_name}' has no field '{field_name}'", kind="NoSuchField")
                obj.fields[field_name] = _read(frame, src_addr)
            case ("matchstruct", value_addr, type_info, dest):
                val = _read(frame, value_addr)
                _write(frame, dest, isinstance(val, StructInstance) and val.type_name == type_info.name)
            case ("matchenum", value_addr, type_info, variant_idx, dest):
                val = _read(frame, value_addr)
                variant_name = type_info.variants[variant_idx][0]
                _write(
                    frame, dest,
                    isinstance(val, EnumInstance) and val.type_name == type_info.name and val.variant == variant_name,
                )
            case ("matchrange", value_addr, lo_addr, hi_addr, inclusive, dest):
                val = _read(frame, value_addr)
                lo = _read(frame, lo_addr) if lo_addr is not None else None
                hi = _read(frame, hi_addr) if hi_addr is not None else None
                _write(frame, dest, _matchrange(val, lo, hi, inclusive))
            case ("matchtype", value_addr, type_info, dest):
                _write(frame, dest, _matches_type(_read(frame, value_addr), type_info))
            case ("matchfail",):
                raise MahRuntimeError("No pattern in 'match' matched the value", kind="MatchFailed")
            case ("deferpush",):
                task.defer_stack.append([])
            case ("deferadd", closure_addr):
                task.defer_stack[-1].append(_read(frame, closure_addr))
            case ("deferpeek", dest):
                _write(frame, dest, bool(task.defer_stack[-1]))
            case ("deferpop", dest):
                _write(frame, dest, task.defer_stack[-1].pop())
            case ("deferscopepop",):
                task.defer_stack.pop()
            case ("deferdepth", dest):
                _write(frame, dest, Decimal(len(task.defer_stack)))
            case ("deferabove", depth_addr, dest):
                _write(frame, dest, len(task.defer_stack) > _read(frame, depth_addr))
            case ("throw", value_addr):
                v = _read(frame, value_addr)
                if not _implements_error(v):
                    v = EnumInstance(
                        "RuntimeError",
                        "TypeMismatch",
                        {
                            "message": (
                                f"Cannot throw a value of type '{type_name_of(v)}': "
                                f"it does not implement Error"
                            )
                        },
                    )
                raise MahThrow(v)
            case ("defmethod", closure_addr, type_name, trait, name, is_method):
                closure = _read(frame, closure_addr)
                entry = method_table.setdefault((type_name, name), {"inherent": None, "traits": {}})
                if type_name.startswith("fn#"):
                    fn_items[0] = True
                if trait is None:
                    entry["inherent"] = (closure, is_method)
                else:
                    entry["traits"][trait] = (closure, is_method)
            case ("callmethod", recv_addr, name, arg_addrs, trait):
                recv = _read(frame, recv_addr)
                fn, include_self = find_method(recv, name, trait)
                values = [_read(frame, a) for a in arg_addrs]
                bound = _bind_method_call(recv, fn, include_self, name, values, [])
                if isinstance(fn, Closure):
                    enter_closure(task, fn, bound)
                else:
                    return_register = _call_native(fn, bound)
            case ("callmethodkw", recv_addr, name, arg_addrs, kwnames, trait):
                recv = _read(frame, recv_addr)
                fn, include_self = find_method(recv, name, trait)
                npos = len(arg_addrs) - len(kwnames)
                values = [_read(frame, a) for a in arg_addrs[:npos]]
                kwargs = [(kwnames[j], _read(frame, arg_addrs[npos + j])) for j in range(len(kwnames))]
                bound = _bind_method_call(recv, fn, include_self, name, values, kwargs)
                if isinstance(fn, Closure):
                    enter_closure(task, fn, bound)
                else:
                    return_register = _call_native(fn, bound)
            case ("callmethodspread", recv_addr, name, vec_addr, map_addr, trait):
                recv = _read(frame, recv_addr)
                fn, include_self = find_method(recv, name, trait)
                values = list(_read(frame, vec_addr).items)
                kwargs = [(k, v) for k, v in _read(frame, map_addr).entries.values()]
                bound = _bind_method_call(recv, fn, include_self, name, values, kwargs)
                if isinstance(fn, Closure):
                    enter_closure(task, fn, bound)
                else:
                    return_register = _call_native(fn, bound)
            case ("detachmethod", recv_addr, name, arg_addrs, trait, dest):
                if task.tx is not None:
                    raise in_atomic("detach")
                recv = _read(frame, recv_addr)
                fn, include_self = find_method(recv, name, trait)
                values = [_read(frame, a) for a in arg_addrs]
                bound = _bind_method_call(recv, fn, include_self, name, values, [])
                if isinstance(fn, Closure):
                    promise = spawn_detached(fn, bound)
                else:
                    promise = PromiseInstance()
                    promise.resolve(_call_native(fn, bound))
                _write(frame, dest, promise)
            case ("detachmethodkw", recv_addr, name, arg_addrs, kwnames, trait, dest):
                if task.tx is not None:
                    raise in_atomic("detach")
                recv = _read(frame, recv_addr)
                fn, include_self = find_method(recv, name, trait)
                npos = len(arg_addrs) - len(kwnames)
                values = [_read(frame, a) for a in arg_addrs[:npos]]
                kwargs = [(kwnames[j], _read(frame, arg_addrs[npos + j])) for j in range(len(kwnames))]
                bound = _bind_method_call(recv, fn, include_self, name, values, kwargs)
                if isinstance(fn, Closure):
                    promise = spawn_detached(fn, bound)
                else:
                    promise = PromiseInstance()
                    promise.resolve(_call_native(fn, bound))
                _write(frame, dest, promise)
            case ("sharedget", k, name, mode, dest):
                _write(frame, dest, threads.get(task, k, name, mode))
            case ("sharedset", k, name, src):
                threads.set(task, k, name, _read(frame, src))
            case ("atomicbegin",):
                threads.begin(task, task.pc - 1)
            case ("atomicend",):
                threads.end(task)
            case ("atomicabort",):
                threads.abort(task)
            case ("retry",):
                threads.retry(task)
            case ("native", impl, arg_addrs, dest, atomic_name):
                if atomic_name is not None and task.tx is not None:
                    raise in_atomic(atomic_name)
                args = [_read(frame, a) for a in arg_addrs]
                result = impl(ctx, args)
                if dest is not None:
                    _write(frame, dest, result)
                else:
                    return_register = result
            case other:
                raise AssertionError(f"invalid linked instruction {other!r}")
        return None

    # M25 (docs/MAHC_FORMAT.md #4.6): every detached task's Promise that
    # failed, in fail order -- checked at program end for ones nobody ever
    # `.await`ed (see the loop after the scheduler below).
    failed_promises: list = []
    # M44: the tasks this VM is stepping, innermost last (an implicit-call
    # sub-task takes its identity from the top).
    stepping: list = []

    def drive(task: Task, pending=None) -> None:
        status, value = step_task(task, pending)
        if status == "done":
            if task.watching_promise is not None:
                task.watching_promise.resolve(value)
        elif status == "failed":
            if task is main_task:
                # Fatal: stops the whole program immediately, exactly like
                # an uncaught runtime error always has (pending timers are
                # abandoned) -- docs/MAHC_FORMAT.md #4.6.
                new_exc = MahRuntimeError(uncaught_report(value))
                new_exc.located = True
                raise new_exc
            if task.watching_promise is not None:
                task.watching_promise.fail(value)
                failed_promises.append(task.watching_promise)
        # status == "suspended": nothing to do here, a continuation is
        # already registered (the `await` case, or a timer).

    # -- M28: one test (docs/MAHC_FORMAT.md #6.10) --------------------------

    def frames_of(value) -> list:
        """A thrown value's backtrace as `(file, line)` pairs, file `None`
        for the entry (test) file -- empty without DEBUG info."""
        debug = linked.debug
        out = []
        if debug is None:
            return out
        for pc in getattr(value, "backtrace", None) or []:
            idx = bisect.bisect_right(debug.pcs, pc) - 1
            if idx < 0:
                continue
            file_idx, line, _col = debug.runs[idx]
            if line:
                out.append((None if file_idx == 0 else debug.file_paths[file_idx], line))
        return out

    def run_job_body():
        """docs/_archive/contracts/M44_threads.md #6.5: the job's root task, then the
        job's event loop; `(ok, copied value)`."""
        nonlocal main_task
        for type_name, method_name, trait, closure, is_method in job.methods:
            entry = method_table.setdefault((type_name, method_name), {"inherent": None, "traits": {}})
            if trait is None:
                entry["inherent"] = (closure, is_method)
            else:
                entry["traits"][trait] = (closure, is_method)
        fn_items[0] = job.fn_items
        ctx.reflect.decorators = job.decorators
        ctx.reflect.hook_types = job.hook_types
        ctx.reflect.hook_params = job.hook_params
        main_task = Task(pc=0, current_frame=None)  # never run: a root failure isn't fatal
        callee = job.callee
        frame = Frame(slots=[NONE_VALUE] * callee.slot_count, static_parent=callee.defining_frame)
        for i, v in enumerate(job.bound):
            frame.slots[i] = v
        root_promise = PromiseInstance()
        root = Task(pc=callee.code_address, current_frame=frame, watching_promise=root_promise)
        with rt.lock:
            rt.job_roots[job.id] = root.id
        drive(root)
        outcome = None
        while True:
            if root_promise.variant == "Failed":
                root_promise.observed = True
                outcome = (False, root_promise.fields["error"])
                break
            if root_promise.variant == "Settled" and not timers and not io.pending:
                break
            if not next_event():
                break
        if outcome is None:
            if root_promise.variant == "Pending":
                return False, thread_error("stuck", JOB_STUCK_MESSAGE)
            for promise in failed_promises:
                if not promise.observed:
                    promise.observed = True
                    outcome = (False, promise.fields["error"])
                    break
        if outcome is None:
            outcome = (True, root_promise.fields["value"])
        ok, value = outcome
        try:
            return ok, copy_value(value, strict=True)
        except NotSendable:
            return False, thread_error("not_sendable", NOT_SENDABLE_MESSAGE)

    def run_test(slot: int) -> TestOutcome:
        closure = main_frame.slots[slot]
        promise = PromiseInstance()
        frame = Frame(slots=[NONE_VALUE] * closure.slot_count, static_parent=closure.defining_frame)
        drive(Task(pc=closure.code_address, current_frame=frame, watching_promise=promise))
        while promise.variant == "Pending":
            if not next_event():
                break
        leftover = bool(timers) or io.pending > 0
        if promise.variant == "Settled":
            return TestOutcome("ok", leftover=leftover)
        if promise.variant == "Pending":
            return TestOutcome(
                "failed", "the test never finished: it waits on a Promise nothing will settle", leftover=leftover
            )
        promise.observed = True
        error = promise.fields["error"]
        if isinstance(error, StructInstance) and display_name(error.type_name) == "SkipTest":
            reason = error.fields.get("reason", "")
            return TestOutcome("skipped", reason if isinstance(reason, str) else to_str(reason), leftover=leftover)
        if isinstance(error, StructInstance) and display_name(error.type_name) == "AssertionError":
            message = _uncaught_message(error) or "assertion failed"
        elif isinstance(error, EnumInstance) and error.type_name == "RuntimeError":
            message = error.fields.get("message", "")
        else:
            m = _uncaught_message(error)
            message = f"Uncaught {display_name(type_name_of(error))}" + ("" if m is None else f": {m}")
        return TestOutcome("failed", message, frames_of(error), leftover)

    if job is not None:
        return run_job_body()

    if not linked.functions:
        raise MahcFormatError("FUNCTIONS section must declare at least one function")
    main_fn = linked.functions[0]
    main_frame = Frame(slots=[NONE_VALUE] * main_fn.slot_count, static_parent=None)
    main_promise = PromiseInstance()
    main_task = Task(pc=main_fn.entry, current_frame=main_frame, watching_promise=main_promise)
    drive(main_task)

    # M33: the program ends once the main task has finished and no timer
    # or I/O operation is pending (docs/MAHC_FORMAT.md #6.4).
    while main_promise.variant != "Settled" or timers or io.pending:
        if not next_event():
            break

    # M25 (docs/MAHC_FORMAT.md #4.6): once the program would otherwise end
    # normally, report the FIRST never-observed failed detached-task
    # Promise (in fail order) as an uncaught error, if there is one.
    for promise in failed_promises:
        if not promise.observed:
            new_exc = MahRuntimeError(uncaught_report(promise.fields["error"]))
            new_exc.located = True
            raise new_exc

    if test_slot is None:
        return None
    return run_test(test_slot)
