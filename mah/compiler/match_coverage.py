"""Usefulness analysis for match arms, including finite constructor payloads."""

from dataclasses import dataclass

from .ast_nodes import BindPat, BoolLit, EnumPat, NumberLit, RangePat, StringLit, StructPat, WildcardPat
from .types import TCon, is_con, prune, subst


@dataclass(frozen=True)
class Constructor:
    key: tuple
    fields: tuple = ()


@dataclass(frozen=True)
class Pattern:
    key: tuple
    args: tuple = ()


def _literal(pattern):
    return (type(pattern).__name__, pattern.value) if pattern is not None else None


def _covers(head, target):
    if head == target:
        return True
    if head[0] != "range":
        return False
    low, high, inclusive = head[1:]
    if target[0] == "range":
        start, end, target_inclusive = target[1:]
    elif target[0] in ("NumberLit", "StringLit"):
        start = end = target
        target_inclusive = True
    else:
        return False
    if low is not None and (start is None or start[0] != low[0] or start[1] < low[1]):
        return False
    if high is None:
        return True
    if end is None or end[0] != high[0]:
        return False
    return end[1] < high[1] or end[1] == high[1] and (inclusive or not target_inclusive)


class Coverage:
    def __init__(self, structs, enums):
        self.structs = structs
        self.enums = enums

    def constructors(self, typ):
        typ = prune(typ)
        if is_con(typ, "Bool"):
            return (Constructor(("BoolLit", False)), Constructor(("BoolLit", True)))
        if is_con(typ, "None"):
            return (Constructor(("enum", "Option", "none")),)
        if is_con(typ, "?"):
            inner = self.constructors(typ.args[0])
            if inner is None:
                return None
            none = Constructor(("enum", "Option", "none"))
            return inner if none in inner else (none, *inner)
        if not isinstance(typ, TCon):
            return None
        info = self.enums.get(typ.name) or self.structs.get(typ.name)
        if info is None:
            return None
        mapping = dict(zip(info.params, typ.args))
        if typ.name in self.enums:
            return tuple(
                Constructor(("enum", typ.name, name), tuple((k, subst(v, mapping)) for k, v in fields.items()))
                for name, fields in info.variants.items()
            )
        return (Constructor(("struct", typ.name), tuple((k, subst(v, mapping)) for k, v in info.fields.items())),)

    def pattern(self, node, typ):
        if isinstance(node, (WildcardPat, BindPat)):
            return None
        if isinstance(node, (BoolLit, NumberLit, StringLit)):
            return Pattern(_literal(node))
        if isinstance(node, RangePat):
            return Pattern(("range", _literal(node.lo), _literal(node.hi), node.inclusive))
        if isinstance(node, EnumPat):
            key = ("enum", node.type_name, node.variant)
        elif isinstance(node, StructPat):
            key = ("struct", node.type_name)
        else:
            return Pattern(("opaque", node.position))
        constructor = next((c for c in self.constructors(typ) or () if c.key == key), None)
        if constructor is None:
            # With an open type, an unrestricted variant still subsumes the
            # same variant. Partial payloads are conservatively distinguished.
            if not all(isinstance(p, (WildcardPat, BindPat)) for _, p in node.fields):
                return Pattern(("opaque", node.position))
            return Pattern(key)
        fields = dict(node.fields)
        args = tuple(self.pattern(fields[name], t) if name in fields else None for name, t in constructor.fields)
        return Pattern(key, args)

    @staticmethod
    def specialize(rows, constructor):
        wildcards = (None,) * len(constructor.fields)
        return [
            (wildcards if head is None else head.args) + tuple(tail)
            for head, *tail in rows
            if head is None or _covers(head.key, constructor.key)
        ]

    def witness(self, rows, query, types):
        """Return a pattern still useful after `rows`, or None if covered."""
        if not rows:
            return query
        if not query or any(all(pattern is None for pattern in row) for row in rows):
            return None
        head, *tail = query
        typ, *rest = types
        domain = self.constructors(typ)
        if head is None:
            present = {row[0].key for row in rows if row[0] is not None}
            missing = [c for c in domain or () if c.key not in present]
            if domain is None or missing:
                defaults = [row[1:] for row in rows if row[0] is None]
                result = self.witness(defaults, tuple(tail), tuple(rest))
                if result is None:
                    return None
                first = Pattern(missing[0].key, (None,) * len(missing[0].fields)) if missing else None
                return (first, *result)
            candidates = [(c, (None,) * len(c.fields)) for c in domain]
        else:
            constructor = next((c for c in domain or () if c.key == head.key), None)
            if constructor is None:
                constructor = Constructor(head.key)
            candidates = [(constructor, head.args)]
        for constructor, args in candidates:
            fields = tuple(t for _, t in constructor.fields)
            result = self.witness(
                self.specialize(rows, constructor), args + tuple(tail), fields + tuple(rest),
            )
            if result is not None:
                count = len(fields)
                return (Pattern(constructor.key, result[:count]), *result[count:])
        return None

    def describe(self, pattern, typ):
        if pattern is None:
            return "_"
        kind, *parts = pattern.key
        if kind == "BoolLit":
            return "true" if parts[0] else "false"
        if kind == "enum" and parts == ["Option", "none"]:
            return "none"
        constructor = next(c for c in self.constructors(typ) if c.key == pattern.key)
        if kind == "enum" and parts == ["Option", "some"]:
            return f"some({self.describe(pattern.args[0], constructor.fields[0][1])})"
        name = ".".join(parts)
        if not constructor.fields and kind == "enum":
            return name
        fields = ", ".join(
            f"{field}: {self.describe(arg, t)}"
            for (field, t), arg in zip(constructor.fields, pattern.args)
        )
        return f"{name} {{ {fields} }}" if fields else f"{name} {{}}"
