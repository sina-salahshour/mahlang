"""The two dynamic calls and built-in element types of a `for` loop."""

from dataclasses import dataclass
from typing import ClassVar

from .ast_nodes import ForStmt


@dataclass(frozen=True)
class Iteration:
    syntax: ForStmt
    # An integer selects a type argument: Map yields keys, not values.
    element_types: ClassVar[dict[str, int | str]] = {
        "Vector": 0, "Map": 0, "String": "String", "Bytes": "Number",
        "Range": "Number", "FromRange": "Number",
    }

    def start(self):
        return ("iter", (), "Iterable", self.syntax.position)

    def step(self):
        return ("next", (), "Iterator", self.syntax.position)
