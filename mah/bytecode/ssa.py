"""Sparse conditional constant propagation over frame-slot SSA.

Each asserted definition has a value number. Live-ins have phi inputs from
the predecessor definitions of the same slot. Phi inputs already share a
physical home, so lowering needs no edge moves, even on loop backedges.
"""

from collections import defaultdict, deque

from .optimizer_ir import _FOLDABLE, _RESTART_OR_RESUME, _UNKNOWN, _const_value, _dest, _fold, _reads, _successors
from .program import Instr


_UNDEFINED = -1
_VARYING = -2
_DYNAMIC_VALUE = 0
_ENTRY_EDGE = -1
_EFFECT_BOUNDARIES = _RESTART_OR_RESUME | {"retry"}


class _FunctionSSA:
    def __init__(self, blocks, entry, captured, constants, strings, intern_const):
        self.blocks = {block.start: block for block in blocks}
        self.entry = entry
        self.captured = captured
        self.constants = constants
        self.strings = strings
        self.intern_const = intern_const
        self.successors = {label: _successors(block, self.blocks) for label, block in self.blocks.items()}
        self.predecessors = defaultdict(list)
        for label, successors in self.successors.items():
            for successor in successors:
                self.predecessors[successor].append(label)
        self.predecessors[entry].append(_ENTRY_EDGE)
        self.definitions = {}
        self.live_ins = defaultdict(dict)
        self.pending_phis = []
        self.phis = defaultdict(list)
        self.expressions = defaultdict(list)
        self.conditions = {}
        self.values = [_VARYING]
        self.constant_ids = {}
        self.users = defaultdict(set)
        self.queue = deque()
        self.queued = set()
        self.executable = set()
        self.edges = set()

    def _value(self, state=_UNDEFINED):
        index = len(self.values)
        self.values.append(state)
        return index

    def _live_in(self, label, addr):
        live_ins = self.live_ins[label]
        if addr not in live_ins:
            live_ins[addr] = self._value()
            self.pending_phis.append((label, addr))
        return live_ins[addr]

    def _read(self, label, definitions, addr):
        if addr[0] != 0 or addr[1] in self.captured:
            return _DYNAMIC_VALUE
        if addr in definitions:
            return definitions[addr]
        return self._live_in(label, addr)

    def build(self):
        for label, block in self.blocks.items():
            definitions = {}
            self.definitions[label] = definitions
            for pc, instr in block.code:
                dest = _dest(instr)
                op = instr.op
                if op == "jmpf":
                    condition = self._read(label, definitions, instr.args[0])
                    self.conditions[label] = condition
                    self.users[condition].add(label)
                if dest is None or dest[0] != 0 or dest[1] in self.captured:
                    continue
                value = _DYNAMIC_VALUE
                if op == "loadk":
                    constant = instr.args[0]
                    if constant not in self.constant_ids:
                        self.constant_ids[constant] = self._value(constant)
                    value = self.constant_ids[constant]
                elif op == "move":
                    value = self._read(label, definitions, instr.args[0])
                elif op in _FOLDABLE:
                    operands = tuple(self._read(label, definitions, addr) for addr in _reads(instr))
                    if _DYNAMIC_VALUE not in operands:
                        value = self._value()
                        self.expressions[label].append((pc, instr, operands, value))
                        for operand in operands:
                            self.users[operand].add(label)
                definitions[dest] = value

        # A predecessor with no local definition passes its incoming value
        # through. Allocate live-ins before following backedges to close cycles.
        for label, addr in self.pending_phis:
            inputs = []
            for pred in self.predecessors[label]:
                value = _DYNAMIC_VALUE
                if pred != _ENTRY_EDGE:
                    definitions = self.definitions[pred]
                    value = definitions[addr] if addr in definitions else self._live_in(pred, addr)
                self.users[value].add(label)
                inputs.append((pred, value))
            self.phis[label].append((self.live_ins[label][addr], inputs))

    def _schedule(self, label):
        if label not in self.queued:
            self.queued.add(label)
            self.queue.append(label)

    def _edge(self, pred, label):
        edge = (pred, label)
        if edge not in self.edges:
            self.edges.add(edge)
            self.executable.add(label)
            self._schedule(label)

    def _update(self, value, state):
        old = self.values[value]
        if state == _UNDEFINED or old == _VARYING or old == state:
            return
        self.values[value] = state if old == _UNDEFINED else _VARYING
        for label in self.users[value]:
            if label in self.executable:
                self._schedule(label)

    def _merge(self, label, inputs):
        state = _UNDEFINED
        for pred, value in inputs:
            if (pred, label) not in self.edges:
                continue
            incoming = self.values[value]
            if incoming == _UNDEFINED:
                continue
            if incoming == _VARYING or (state != _UNDEFINED and state != incoming):
                return _VARYING
            state = incoming
        return state

    def _evaluate(self, op, operands):
        states = [self.values[value] for value in operands]
        if _VARYING in states:
            return _VARYING
        if _UNDEFINED in states:
            return _UNDEFINED
        values = [_const_value(self.constants[state], self.strings) for state in states]
        if _UNKNOWN in values:
            return _VARYING
        result = _fold(op, values)
        return _VARYING if result is _UNKNOWN else self.intern_const(result)

    def _condition(self, label):
        state = self.values[self.conditions[label]]
        return _const_value(self.constants[state], self.strings) if state >= 0 else _UNKNOWN

    def _visit(self, label):
        for value, inputs in self.phis[label]:
            self._update(value, self._merge(label, inputs))
        for _, instr, operands, value in self.expressions[label]:
            self._update(value, self._evaluate(instr.op, operands))
        successors = self.successors[label]
        if label in self.conditions:
            state = self.values[self.conditions[label]]
            if state == _UNDEFINED:
                return
            condition = self._condition(label)
            if condition is not _UNKNOWN:
                successors = successors[:-1] if condition else successors[-1:]
        for successor in successors:
            self._edge(label, successor)

    def solve(self):
        self._edge(_ENTRY_EDGE, self.entry)
        while self.queue:
            while self.queue:
                label = self.queue.popleft()
                self.queued.remove(label)
                self._visit(label)
            # If a reachable condition was left undefined, conservative
            # edges keep its successors' phi inputs in the solution.
            for label in self.executable.copy():
                if label in self.conditions and self.values[self.conditions[label]] == _UNDEFINED:
                    for successor in self.successors[label]:
                        self._edge(label, successor)

    def rewrite(self):
        for label in sorted(self.executable):
            block = self.blocks[label]
            replacements = {
                pc: Instr("loadk", (self.values[value], _dest(instr)))
                for pc, instr, _, value in self.expressions[label]
                if self.values[value] >= 0
            }
            if label in self.conditions:
                condition = self._condition(label)
                if condition is not _UNKNOWN:
                    pc, instr = block.code[-1]
                    target = instr.args[-1]
                    replacements[pc] = None if condition or target == block.end else Instr("jmp", (target,))
            if replacements:
                block.code = [
                    (pc, replacements.get(pc, instr))
                    for pc, instr in block.code
                    if pc not in replacements or replacements[pc] is not None
                ]


def propagate_constants(blocks, captured, handlers, owners, constants, strings, intern_const):
    # A handler can observe the frame at any point in its protected range.
    # A resumed await or transaction can re-enter it without a normal edge.
    # Keep these functions in the existing P6 pipeline until SSA models those
    # incoming states. Globals and captured bindings also stay in memory.
    excluded = {0, *(owners[target] for _, _, target, _ in handlers)}
    grouped = defaultdict(list)
    for block in blocks:
        if block.owner not in excluded:
            if any(instr.op in _EFFECT_BOUNDARIES for _, instr in block.code):
                excluded.add(block.owner)
            else:
                grouped[block.owner].append(block)
    for owner, function_blocks in grouped.items():
        if owner in excluded:
            continue
        ssa = _FunctionSSA(function_blocks, owner, captured[owner], constants, strings, intern_const)
        ssa.build()
        if ssa.expressions or ssa.conditions:
            ssa.solve()
            ssa.rewrite()
    return grouped.keys() - excluded
