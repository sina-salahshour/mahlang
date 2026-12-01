"""Instruction and block semantics shared by the compiler's optimization passes."""

from dataclasses import dataclass
from operator import add, ge, gt, le, lt, mul, neg, sub

from .format import OPCODES, TAG_FALSE, TAG_INT, TAG_NONE, TAG_STR, TAG_TRUE
from .program import Instr

# Every instruction with a frame destination writes its last operand.
_WRITES = frozenset("""
    move loadk add sub mul div idiv mod pow eq neq lt gt and or neg le ge not
    closure retval detach detachmethod await detachkw detachmethodkw struct enum
    getfield matchstruct matchenum matchrange vector map matchtype loadtype
    paramhooks deferpeek deferpop deferdepth deferabove native sharedget
""".split())
_ADDRESS_ARGS = {
    op: tuple((i, kind == "A*") for i, kind in enumerate(kinds) if kind.startswith("A"))
    for op, (_, kinds) in OPCODES.items()
}
_READ_ARGS = {op: args[:-1] if op in _WRITES else args for op, args in _ADDRESS_ARGS.items()}
_JUMPS = {"jmp", "jmpf", "jmpset"}
_EXITS = {"ret", "halt", "throw", "matchfail", "retry"}
_RESTART_OR_RESUME = {"atomicbegin", "atomicend", "atomicabort", "await"}
_BLOCK_ENDS = _JUMPS | _EXITS | _RESTART_OR_RESUME
_DISCARDABLE = {"loadk", "move", "eq", "neq", "not", "and", "or"}
_INTEGER_OPS = {"add": add, "sub": sub, "mul": mul, "neg": neg}
_ORDERED_OPS = {"lt": lt, "gt": gt, "le": le, "ge": ge}
_UNKNOWN = object()


@dataclass
class _Block:
    start: int
    end: int
    owner: int
    code: list[tuple[int, Instr]]


def _reads(instr):
    for index, many in _READ_ARGS[instr.op]:
        operand = instr.args[index]
        if many:
            yield from operand
        elif operand is not None:
            yield operand


def _dest(instr):
    return instr.args[-1] if instr.op in _WRITES else None


def _rewrite_addrs(instr, mapping, *, reads_only=False):
    if not mapping:
        return instr
    args = None
    address_args = _READ_ARGS if reads_only else _ADDRESS_ARGS
    for index, many in address_args[instr.op]:
        operand = instr.args[index]
        updated = tuple(mapping.get(addr, addr) for addr in operand) if many else mapping.get(operand, operand)
        if updated != operand:
            if args is None:
                args = list(instr.args)
            args[index] = updated
    return instr if args is None else Instr(instr.op, tuple(args))


def _const_value(const, strings):
    if const.tag == TAG_INT:
        return const.value
    if const.tag == TAG_STR:
        return strings[const.value]
    return {TAG_TRUE: True, TAG_FALSE: False, TAG_NONE: None}.get(const.tag, _UNKNOWN)


def _fold(op, values):
    if op == "not":
        return not values[0]
    if op == "and":
        return bool(values[0]) and bool(values[1])
    if op == "or":
        return bool(values[0]) or bool(values[1])
    if op == "eq" or op == "neq":
        equal = type(values[0]) is type(values[1]) and values[0] == values[1]
        return equal if op == "eq" else not equal
    if op in _ORDERED_OPS and type(values[0]) is type(values[1]) and type(values[0]) in (int, str):
        return _ORDERED_OPS[op](*values)
    if op in _INTEGER_OPS and all(type(value) is int and abs(value) < 10**28 for value in values):
        result = _INTEGER_OPS[op](*values)
        if abs(result) < 10**28:
            return result
    return _UNKNOWN


_FOLDABLE = _INTEGER_OPS.keys() | _ORDERED_OPS.keys() | {"eq", "neq", "not", "and", "or"}


def _successors(block, blocks):
    tail = block.code[-1][1] if block.code else None
    if tail is not None and tail.op == "jmp":
        return (tail.args[-1],)
    if tail is not None and tail.op in _EXITS:
        return ()
    following = blocks.get(block.end)
    successors = (block.end,) if following is not None and following.owner == block.owner else ()
    if tail is not None and tail.op in _JUMPS:
        return (*successors, tail.args[-1])
    return successors
