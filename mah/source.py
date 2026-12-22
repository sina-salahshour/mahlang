"""Source spans and string literal decoding shared by the front end."""

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class SyntaxDiagnostic:
    message: str
    position: int
    length: int | None = None


class SourceSyntaxError(SyntaxError):
    def __init__(self, message: str, position: int, length: int):
        super().__init__(f"{message} at position {position}")
        self.diagnostic = SyntaxDiagnostic(message, position, length)


_ESCAPED_CHARS = {
    "\\": "\\", '"': '"', "'": "'", "a": "\a", "b": "\b", "f": "\f",
    "n": "\n", "r": "\r", "t": "\t", "v": "\v", "\n": "",
}
_HEX_WIDTHS = {"x": 2, "u": 4, "U": 8}
_OCTAL = re.compile(r"[0-7]{1,3}")
_HEX = frozenset("0123456789abcdefABCDEF")
_ESCAPE_OR_SURROGATE = re.compile(r"\\|[\ud800-\udfff]")
_UNICODE_ESCAPE = re.compile(r"\\(?:u([0-9a-fA-F]{4})|U([0-9a-fA-F]{8}))")


def decode_string_literal(raw: str, offset: int = 0) -> str:
    """Decode a string's contents, reporting invalid escapes in source offsets."""
    parts = []
    cursor = 0
    while match := _ESCAPE_OR_SURROGATE.search(raw, cursor):
        start = match.start()
        parts.append(raw[cursor:start])
        if raw[start] != "\\":
            raise SourceSyntaxError("Isolated Unicode surrogate in string literal", offset + start, 1)

        marker = raw[start + 1 : start + 2]
        cursor = start + 2
        if marker in _ESCAPED_CHARS:
            parts.append(_ESCAPED_CHARS[marker])
        elif marker in _HEX_WIDTHS:
            width = _HEX_WIDTHS[marker]
            digits = raw[cursor : cursor + width].split("\\", 1)[0]
            cursor += len(digits)
            if len(digits) != width or any(digit not in _HEX for digit in digits):
                raise SourceSyntaxError(f"Expected {width} hex digits in \\{marker} escape", offset + start, cursor - start)
            value = int(digits, 16)
            if value > 0x10FFFF:
                raise SourceSyntaxError("Unicode escape is above U+10FFFF", offset + start, cursor - start)
            if 0xD800 <= value <= 0xDFFF:
                pair = _UNICODE_ESCAPE.match(raw, cursor) if value <= 0xDBFF else None
                low = int(pair.group(1) or pair.group(2), 16) if pair else 0
                if not 0xDC00 <= low <= 0xDFFF:
                    raise SourceSyntaxError("Isolated Unicode surrogate escape", offset + start, cursor - start)
                value = 0x10000 + ((value - 0xD800) << 10) + (low - 0xDC00)
                cursor = pair.end()
            parts.append(chr(value))
        elif octal := _OCTAL.match(raw, start + 1):
            cursor = octal.end()
            parts.append(chr(int(octal.group(), 8)))
        elif marker == "N":
            raise SourceSyntaxError("Named Unicode escapes are unsupported", offset + start, 2)
        elif marker and 0xD800 <= ord(marker) <= 0xDFFF:
            raise SourceSyntaxError("Isolated Unicode surrogate in string literal", offset + start + 1, 1)
        else:
            # Unknown escapes are retained as written.
            parts.append(raw[start:cursor])
    return "".join(parts) + raw[cursor:]
