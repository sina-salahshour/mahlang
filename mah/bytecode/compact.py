"""Remove constant and string pool entries left unused by lowering."""

from .format import OPCODES, TAG_DEC, TAG_STR
from .program import Instr


def compact_pools(program):
    used_constants, used_strings = set(), set()

    def mark_constant(index):
        used_constants.add(index)
        value = program.constants[index]
        if value.tag in (TAG_DEC, TAG_STR):
            used_strings.add(value.value)
        return index

    def mark_string(index):
        used_strings.add(index)
        return index

    _visit_refs(program, mark_constant, mark_string, rewrite=False)
    if len(used_constants) == len(program.constants) and len(used_strings) == len(program.strings):
        return

    # Keep pool order so artifacts remain deterministic, and so early
    # indices stay cheap to encode as varints.
    constants = sorted(used_constants)
    strings = sorted(used_strings)
    constant_index = {old: new for new, old in enumerate(constants)}
    string_index = {old: new for new, old in enumerate(strings)}
    _visit_refs(program, constant_index.__getitem__, string_index.__getitem__, rewrite=True)
    program.constants = [program.constants[index] for index in constants]
    for value in program.constants:
        if value.tag in (TAG_DEC, TAG_STR):
            value.value = string_index[value.value]
    program.strings = [program.strings[index] for index in strings]


def _visit_refs(program, constant, string, *, rewrite):
    """Use the operand schema for CODE and visit every non-CODE table."""
    for pc, instruction in enumerate(program.code):
        kinds = OPCODES[instruction.op][1]
        args = instruction.args
        if not any(kind in ("K", "S", "S?", "S*") for kind in kinds):
            continue
        remapped = []
        for kind, value in zip(kinds, args, strict=True):
            if kind == "K":
                value = constant(value)
            elif kind in ("S", "S?") and value is not None:
                value = string(value)
            elif kind == "S*":
                value = tuple(string(index) for index in value)
            remapped.append(value)
        if rewrite:
            program.code[pc] = Instr(instruction.op, tuple(remapped))

    def attr(obj, field, convert=string):
        value = getattr(obj, field)
        if value is not None:
            remapped = convert(value)
            if rewrite:
                setattr(obj, field, remapped)

    def names(values):
        return [string(index) for index in values]

    for decl in program.types:
        attr(decl, "name")
        attr(decl, "fields", names)
        attr(decl, "variants", lambda variants: [(string(name), names(fields)) for name, fields in variants])
    for native in program.natives:
        attr(native, "name")
    for function in program.functions:
        attr(function, "name")
        attr(function, "params", lambda params: [(string(name), default) for name, default in params])
    if program.debug:
        attr(program.debug, "files", names)
    for entry in program.tests:
        attr(entry, "name")
    if program.meta is None:
        return

    seen = set()

    def typeref(ref):
        if ref is None or id(ref) in seen:
            return
        seen.add(id(ref))
        attr(ref, "name")
        for child in ref.args:
            typeref(child)
        typeref(ref.ret)
        for child in ref.throws or ():
            typeref(child)

    for function in program.meta.functions:
        attr(function, "doc")
        attr(function, "type_params", names)
        for param in function.params:
            typeref(param.type)
            attr(param, "doc")
            if param.default == 2:
                attr(param, "const", constant)
        typeref(function.returns)
        for ref in function.throws or ():
            typeref(ref)
    for decl, meta in zip(program.types, program.meta.types, strict=True):
        attr(meta, "doc")
        attr(meta, "type_params", names)
        body = []
        if decl.kind == 0:
            for ref, doc in meta.body:
                typeref(ref)
                body.append((ref, None if doc is None else string(doc)))
        else:
            for doc, refs in meta.body:
                for ref in refs:
                    typeref(ref)
                body.append((None if doc is None else string(doc), refs))
        if rewrite:
            meta.body = body
