"""Optimize compiler-generated instructions before assigning final bytecode PCs.

Block labels are the original instruction indices. Function ownership and the
first temporary slot come from codegen, which emits nested bodies inline.
Slot reuse applies to depth-zero compiler temporaries.
"""

from collections import Counter, defaultdict
from heapq import heappop, heappush

from .optimizer_ir import (
    _BLOCK_ENDS, _DISCARDABLE, _FOLDABLE, _JUMPS, _RESTART_OR_RESUME, _UNKNOWN,
    _Block, _const_value, _dest, _fold, _reads, _rewrite_addrs, _successors,
)
from .program import Instr
from .ssa import propagate_constants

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
    by_label = {block.start: block for block in blocks}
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
        todo.extend(block_at[label] for label in _successors(block, by_label))
        todo.extend(exceptional[i])
    return [block for i, block in enumerate(blocks) if i in seen]


def _remove_dead_writes(blocks, temp_starts, promoted, captured):
    reads = Counter()
    definitions = defaultdict(list)
    inputs = {}
    for block in blocks:
        owner = block.owner
        first = temp_starts[owner]
        named = owner in promoted
        excluded = captured[owner]
        for pc, instr in block.code:
            dest = _dest(instr)
            slots = tuple(
                (owner, slot)
                for depth, slot in _reads(instr)
                if depth == 0 and (slot >= first or (named and slot not in excluded))
            )
            reads.update(slots)
            if instr.op in _DISCARDABLE and dest[0] == 0 and (dest[1] >= first or (named and dest[1] not in excluded)):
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


def _captured_slots(code, owners, parents):
    captured = defaultdict(set)
    for pc, instr in enumerate(code):
        owner = owners[pc]
        if not owner:
            continue
        dest = _dest(instr)
        addresses = (*_reads(instr), dest) if dest is not None else _reads(instr)
        for depth, slot in addresses:
            if depth:
                ancestor = owner
                for _ in range(depth):
                    ancestor = parents[ancestor]
                captured[ancestor].add(slot)
    return captured


def _remove_fallthrough_jumps(blocks):
    """Drop unconditional jumps that become fallthrough after other passes."""
    next_pc = None
    for block in reversed(blocks):
        kept = []
        for pc, instruction in reversed(block.code):
            if instruction.op == "jmp" and next_pc is not None and pc < instruction.args[0] <= next_pc:
                # All intervening original PCs have already been removed.
                # The relocation pass maps the target and fallthrough to next_pc.
                continue
            kept.append((pc, instruction))
            next_pc = pc
        block.code = list(reversed(kept))


def optimize_code(code, buf, functions, constants, strings, intern_const, *, ssa):
    owners, positions, handlers, temp_starts = buf.owners, buf.positions, buf.handlers, buf.temp_starts
    blocks = _blocks(code, owners, functions, handlers)
    writes = {owner: Counter() for owner in temp_starts}
    for pc, instr in enumerate(code):
        dest = _dest(instr)
        if dest is not None and dest[0] == 0 and dest[1] >= temp_starts[owners[pc]]:
            writes[owners[pc]][dest] += 1
    for block in blocks:
        _simplify(block, temp_starts[block.owner], writes[block.owner], constants, strings, intern_const)
    captured = _captured_slots(code, owners, buf.parents) if ssa else defaultdict(set)
    promoted = propagate_constants(blocks, captured, handlers, owners, constants, strings, intern_const) if ssa else set()
    blocks = _reachable(blocks, functions, handlers)
    _remove_dead_writes(blocks, temp_starts, promoted, captured)
    _remove_fallthrough_jumps(blocks)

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
