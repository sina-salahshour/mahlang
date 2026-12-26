"""Shared semantic description for bracket reads and writes.

This is the first small HIR pilot (roadmap Step 8A): the checker and codegen
consume the same trait, method, operands, source span, and evaluation order
without making codegen depend on checker results.
"""

from dataclasses import dataclass
from typing import Literal

from .ast_nodes import Index


@dataclass(frozen=True)
class IndexOperation:
    kind: Literal["read", "write"]
    required_trait: Literal["Index", "IndexAssign"]
    method: Literal["index", "index_assign"]
    receiver: object
    arguments: tuple[object, ...]
    position: int
    evaluation_order: tuple[str, ...]


def index_read(expr: Index) -> IndexOperation:
    return IndexOperation("read", "Index", "index", expr.obj, (expr.key,), expr.position, ("receiver", "key"))


def index_write(expr: Index, value: object) -> IndexOperation:
    return IndexOperation(
        "write", "IndexAssign", "index_assign", expr.obj, (expr.key, value), expr.position,
        ("value", "receiver", "key"),
    )
