"""Optimize compiler-generated instructions before assigning final bytecode PCs.

Block labels are the original instruction indices. Function ownership and the
first temporary slot come from codegen, which emits nested bodies inline.
Only depth-zero compiler temporaries participate in value and slot analysis.
"""

from collections import Counter, defaultdict
from dataclasses import dataclass
from heapq import heappop, heappush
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


def _blocks(code, owners, functions, handlers):
    leaders = {fn.entry for fn in functions}
    for start, end, handler, _ in handlers:
        leaders.update((start, end, handler))
    for pc, instr in enumerate(code):
        if instr.op in _JUMPS:
            leaders.add(instr.args[-1])
        if instr.op in _RESTART_OR_RESUME:
            leaders.add(pc)
        if instr.op in _BLOCK_ENDS:
            leaders.add(pc + 1)
        if pc and owners[pc] != owners[pc - 1]:
            leaders.add(pc)
    leaders.add(len(code))
    labels = sorted(leaders)
    return [
        _Block(start, end, owners[start], list(enumerate(code[start:end], start)))
        for start, end in zip(labels, labels[1:])
    ]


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


def _simplify(block, temp_start, writes, constants, strings, intern_const):
    known = {}
    copies = {}
    defined = set()
    code = []
    for pc, instr in block.code:
        instr = _rewrite_addrs(instr, copies, reads_only=True)
        op = instr.op
        dest = _dest(instr)
        if op == "jmpf" and instr.args[0] in known:
            if known[instr.args[0]]:
                continue
            instr = Instr("jmp", (instr.args[-1],))
        if instr.op == "jmp" and instr.args[0] == block.end:
            continue
        if dest is not None and dest[0] == 0 and dest[1] >= temp_start:
            value = _UNKNOWN
            if op == "loadk":
                value = _const_value(constants[instr.args[0]], strings)
            elif op == "move":
                src = instr.args[0]
                value = known.get(src, _UNKNOWN)
            elif op in _FOLDABLE:
                values = [known.get(addr, _UNKNOWN) for addr in _reads(instr)]
                if _UNKNOWN not in values:
                    value = _fold(op, values)
                    if value is not _UNKNOWN:
                        instr = Instr("loadk", (intern_const(value), dest))
            known.pop(dest, None)
            copies.pop(dest, None)
            if value is not _UNKNOWN:
                known[dest] = value
            if op == "move" and src != dest and src in defined and writes[src] == 1:
                copies[dest] = src
            defined.add(dest)
        code.append((pc, instr))
    block.code = code


def _reachable(blocks, functions, handlers):
    block_at = {block.start: i for i, block in enumerate(blocks)}
    block_at[blocks[-1].end] = len(blocks)
    exceptional = defaultdict(list)
    for start, end, target, _ in handlers:
        for index in range(block_at[start], block_at[end]):
            exceptional[index].append(block_at[target])

    todo = [block_at[fn.entry] for fn in functions]
    seen = set()
    while todo:
        i = todo.pop()
        if i in seen:
            continue
        seen.add(i)
        block = blocks[i]
        last_op = block.code[-1][1].op if block.code else None
        if last_op in _JUMPS:
            todo.append(block_at[block.code[-1][1].args[-1]])
        if last_op not in _EXITS and last_op != "jmp" and i + 1 < len(blocks):
            if blocks[i + 1].owner == block.owner:
                todo.append(i + 1)
        todo.extend(exceptional[i])
    return [block for i, block in enumerate(blocks) if i in seen]


def _remove_dead_temps(blocks, temp_starts):
    reads = Counter()
    definitions = defaultdict(list)
    inputs = {}
    for block in blocks:
        owner = block.owner
        first = temp_starts[owner]
        for pc, instr in block.code:
            dest = _dest(instr)
            slots = tuple((owner, slot) for depth, slot in _reads(instr) if depth == 0 and slot >= first)
            reads.update(slots)
            if instr.op in _DISCARDABLE and dest[0] == 0 and dest[1] >= first:
                definitions[owner, dest[1]].append(pc)
                inputs[pc] = slots
    unused = [key for key in definitions if not reads[key]]
    removed = set()
    while unused:
        for pc in definitions[unused.pop()]:
            removed.add(pc)
            for key in inputs[pc]:
                reads[key] -= 1
                if reads[key] == 0 and key in definitions:
                    unused.append(key)
    for block in blocks:
        block.code = [(pc, instr) for pc, instr in block.code if pc not in removed]


def _slot_layout(blocks, owners, handlers, temp_starts):
    # A value used outside its defining block keeps a dedicated slot. This
    # includes exception-edge values and anything live across a resume.
    fixed = {owner: set() for owner in temp_starts}
    for _, _, target, slot in handlers:
        owner = owners[target]
        if slot >= temp_starts[owner]:
            fixed[owner].add(slot)
    occurrences = defaultdict(dict)
    for block in blocks:
        owner = block.owner
        first = temp_starts[owner]
        intervals = occurrences[block.start]
        for pc, instr in block.code:
            for depth, slot in _reads(instr):
                if depth == 0 and slot >= first:
                    if slot not in intervals:
                        fixed[owner].add(slot)
                    else:
                        intervals[slot][1] = pc
            dest = _dest(instr)
            if dest is not None and dest[0] == 0 and dest[1] >= first:
                slot = dest[1]
                interval = intervals.setdefault(slot, [pc, pc])
                interval[1] = pc
        # A slot with definitions in several blocks may also need to survive
        # entry along a different edge. Keep its identity stable throughout.
    seen = defaultdict(set)
    for block in blocks:
        slots = occurrences[block.start].keys()
        fixed[block.owner].update(seen[block.owner] & slots)
        seen[block.owner].update(slots)

    slots_by_owner = {
        owner: {slot: (0, i) for i, slot in enumerate(sorted(slots), temp_starts[owner])}
        for owner, slots in fixed.items()
    }
    starts = {owner: temp_starts[owner] + len(slots) for owner, slots in fixed.items()}
    counts = starts.copy()
    for block in blocks:
        pinned = slots_by_owner[block.owner]
        mapping = {(0, old): new for old, new in pinned.items()}
        active, free = [], []
        next_slot = starts[block.owner]
        # The interval dictionary is in order of first definition. Endpoints
        # are inclusive so a definition never aliases an operand of its own
        # instruction.
        for slot, (start, end) in occurrences[block.start].items():
            if slot in pinned:
                continue
            while active and active[0][0] < start:
                _, released = heappop(active)
                heappush(free, released)
            if free:
                new = heappop(free)
            else:
                new = next_slot
                next_slot += 1
            heappush(active, (end, new))
            mapping[0, slot] = (0, new)
        counts[block.owner] = max(counts[block.owner], next_slot)
        block.code = [(pc, _rewrite_addrs(instr, mapping)) for pc, instr in block.code]
    return counts, slots_by_owner


def optimize_code(code, positions, owners, functions, handlers, temp_starts, constants, strings, intern_const):
    blocks = _blocks(code, owners, functions, handlers)
    writes = {owner: Counter() for owner in temp_starts}
    for pc, instr in enumerate(code):
        dest = _dest(instr)
        if dest is not None and dest[0] == 0 and dest[1] >= temp_starts[owners[pc]]:
            writes[owners[pc]][dest] += 1
    for block in blocks:
        _simplify(block, temp_starts[block.owner], writes[block.owner], constants, strings, intern_const)
    blocks = _reachable(blocks, functions, handlers)
    _remove_dead_temps(blocks, temp_starts)

    emitted = [pc for block in blocks for pc, _ in block.code]
    relocation = [0] * (len(code) + 1)
    for pc in emitted:
        relocation[pc + 1] = 1
    for pc in range(1, len(relocation)):
        relocation[pc] += relocation[pc - 1]
    handlers = [entry for entry in handlers if relocation[entry[0]] < relocation[entry[1]]]
    slot_counts, slots = _slot_layout(blocks, owners, handlers, temp_starts)

    out = []
    for block in blocks:
        for _, instr in block.code:
            if instr.op in _JUMPS:
                instr = Instr(instr.op, (*instr.args[:-1], relocation[instr.args[-1]]))
            out.append(instr)
    for fn in functions:
        fn.slot_count = slot_counts[fn.entry]
        fn.entry = relocation[fn.entry]
    return out, [positions[pc] for pc in emitted], [
        (relocation[start], relocation[end], relocation[target], slots[owners[target]].get(slot, (0, slot))[1])
        for start, end, target, slot in handlers
    ]
