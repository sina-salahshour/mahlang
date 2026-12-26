"""Shared semantic description for bracket reads and writes.

This is the first small HIR pilot (roadmap Step 8A): the checker and codegen
consume the same trait, method, operands, source span, and evaluation order
without making codegen depend on checker results.
"""

from dataclasses import dataclass

from .ast_nodes import Index


@dataclass(frozen=True)
class IndexDispatch:
    required_trait: str
    method: str
    # Indices in call order (receiver, key, optional value).
    evaluation_order: tuple[int, ...]


READ = IndexDispatch("Index", "index", (0, 1))
WRITE = IndexDispatch("IndexAssign", "index_assign", (2, 0, 1))


@dataclass(frozen=True)
class IndexOperation:
    dispatch: IndexDispatch
    syntax: Index
    operands: tuple[object, ...]

    def evaluate(self, visit):
        """Visit in evaluation order and return results in method-call order."""
        results = [None] * len(self.operands)
        for index in self.dispatch.evaluation_order:
            results[index] = visit(self.operands[index], index)
        return results[0], tuple(results[1:])


def index_read(expr: Index) -> IndexOperation:
    return IndexOperation(READ, expr, (expr.obj, expr.key))


def index_write(expr: Index, value: object) -> IndexOperation:
    return IndexOperation(WRITE, expr, (expr.obj, expr.key, value))
