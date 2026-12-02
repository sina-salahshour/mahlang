"""Structural MAHC operand, instruction, section, and decoder contracts."""

import ast
import inspect
from pathlib import Path
import re
import textwrap

from mah.bytecode import decode, format as wire, leb128

ROOT = Path(__file__).resolve().parents[1]
RUST_DECODER = "runtime/src/decode.rs"

# Shared operand kinds apply to every occurrence in OPCODES. The names before
# the first dot are the literal operand names used by the format tables.
OPERANDS = {
    "A": (0, "depth:varuint slot:varuint depth=0:local depth>0:static-parent"),
    "A?": (0, "biased-depth:varuint zero:absent nonzero:depth-minus-one+slot:varuint"),
    "A*": (0, "count:varuint empty ordered-addresses"),
    "S*": (1, "count:varuint empty ordered-string-indices distinct-keyword-names-by-text"),
    "K": (0, "varuint CONSTANTS-index"),
    "S": (0, "varuint STRINGS-index zero:first-entry"),
    "S?": (0, "varuint zero:absent nonzero:STRINGS-index-plus-one"),
    "L": (0, "varuint absolute-instruction-index forward backward self-target"),
    "F": (0, "varuint FUNCTIONS-index"),
    "T": (0, "varuint implicit-built-in-or-user-type-index"),
    "N": (0, "varuint opcode-specific-index-or-mode"),
    "X": (0, "varuint NATIVES-index"),
    "B": (0, "u8 0:false 1:true other:invalid"),
}

LAST_MINORS = {"payload.types.implicit-legacy": 3}


OPCODE_VARIANTS = {
    "halt": "finish-current-task-with-none",
    "move": "scalar-value-copy managed-reference-alias unwritten-source:none",
    "loadk": "none bool signed-zigzag-integer decimal-text string",
    "jmp": "forward backward self-target",
    "jmpf": "falsy:branch truthy:fallthrough",
    "jmpset": "bound-including-none:branch absent:default-fallthrough",
    "add": "number-pair string-either-side:Printable-concatenation unsupported-pair:error",
    "sub": "number-pair nonnumber:error",
    "mul": "number-pair string*integral-number either-order nonpositive-repeat:empty fractional-repeat:error",
    "div": "number-pair decimal-rounding zero-divisor:error nonnumber:error",
    "idiv": "number-pair quotient-truncated-toward-zero zero-divisor:error nonnumber:error",
    "mod": "number-pair sign-of-dividend zero-divisor:error nonnumber:error",
    "pow": "number-pair integral-or-fractional-exponent decimal-domain-and-overflow-errors",
    "eq": "number-value string-content bool-value none object-identity mixed-types:false",
    "neq": "number-value string-content bool-value none object-identity mixed-types:true",
    "lt": "number-pair string-pair:code-point-order unsupported-pair:error",
    "le": "number-pair string-pair:code-point-order equality-included unsupported-pair:error",
    "gt": "number-pair string-pair:code-point-order unsupported-pair:error",
    "ge": "number-pair string-pair:code-point-order equality-included unsupported-pair:error",
    "and": "both-operands-evaluated canonical-bool truthiness",
    "or": "both-operands-evaluated canonical-bool truthiness",
    "neg": "number decimal-sign nonnumber:error",
    "not": "truthiness canonical-bool",
    "closure": "function-entry static-parent:capture uncaptured captured escaping-frame",
    "call": "positional-list empty nonempty fresh-frame return-link bad-callee-or-arity",
    "callkw": "positional-prefix keyword-suffix none/all/mixed-keywords defaults fresh-frame",
    "ret": "return-register pop-return-link finish-task-if-empty",
    "retval": "current-return-register read-after-call",
    "callmethod": "positional-list inherent trait-qualified callable-field receiver-or-associated",
    "defmethod": "inherent trait-qualified associated receiver-bearing override-previous",
    "callmethodkw": "inherent trait-qualified callable-field positional-prefix keyword-suffix defaults",
    "callspread": "positional-Vector keyword-Map-with-String-keys ordinary-keyword-binding",
    "callmethodspread": "positional-Vector keyword-Map-with-String-keys optional-trait receiver-binding",
    "detach": "bind-before-spawn positional-list eager-run immediate-completion-or-suspension",
    "detachmethod": "bind-before-spawn optional-trait Mah-target-eager-run native-target-settled",
    "await": "nonpromise:error pending:suspend settled:copy-value",
    "detachkw": "bind-before-spawn positional-prefix keyword-suffix eager-run completion-or-suspension",
    "detachmethodkw": "optional-trait positional-prefix keyword-suffix bind-before-spawn native-target-settled",
    "struct": "user-struct zero-or-more-fields declaration-order fresh-identity",
    "enum": "builtin-or-user-enum valid-variant field-count declaration-order Option.none:singleton",
    "getfield": "struct enum existing-name missing-name:error wrong-receiver:error",
    "setfield": "struct enum mutate-all-aliases missing-name:error wrong-receiver:error",
    "matchstruct": "same-struct-type true other-type false",
    "matchenum": "same-enum-type-and-variant true different-type-or-variant false",
    "matchfail": "raise-MatchFailed",
    "matchrange": "lo-only hi-only both-bounds half-open closed all-numbers all-strings mixed-types:false",
    "vector": "empty ordered-elements mutable-identity",
    "map": "empty alternating-key-value-pairs String/Number/Bool-keys duplicate:last-value stable-insertion-order",
    "matchtype": "exact-struct-type any-variant-of-enum Option Promise RuntimeError no-match:false",
    "loadtype": "kind=0:builtin-or-user-type kind=1:primitive-code-0-through-7",
    "spread": "flag=0:append-Vector-items flag=1:insert-Map-entries duplicate-or-nonstring-key:error",
    "decorate": "function parameter user-type struct-field enum-variant source-order duplicate-target:error",
    "paramhooks": "function-index parameter-index original-function-identity missing-data:none",
    "deferpush": "per-task-scope-stack push-empty-scope",
    "deferadd": "push-closure-in-current-scope",
    "deferpeek": "empty:false nonempty:true",
    "deferpop": "pop-last-closure-for-LIFO-run",
    "deferscopepop": "pop-empty-scope",
    "deferdepth": "save-current-scope-count",
    "deferabove": "compare-current-count-to-saved-depth true-if-deeper",
    "native": "native-index exact-arity optional-destination ignore-return-or-write-value",
    "throw": "checked-Error-or-RuntimeError same-frame-handler unwind-callers fail-task",
    "sharedget": "mode=0:copy mode=1:transaction-working-value invalid-mode:link-error",
    "sharedset": "define-or-replace outside-atomic inside-atomic-write-set",
    "atomicbegin": "new-transaction nested-savepoint",
    "atomicend": "nested-completion outer-commit conflict:restart",
    "atomicabort": "rollback exception-exit",
    "retry": "require-transaction rollback-and-wait-for-read-set restart-on-change",
}

# Cases whose first valid file minor differs from that of the opcode itself.
VERSIONED_VARIANTS = {
    "add.bytes": (17, "two-Bytes new-Bytes no-source-mutation String-rule-takes-precedence"),
    "eq.type": (14, "Type-kind-and-index-value-equality"),
    "neq.type": (14, "negate-Type-kind-and-index-value-equality"),
    "eq.bytes": (17, "Bytes-content-equality Bytes-versus-Vector:false"),
    "neq.bytes": (17, "negate-Bytes-content-equality Bytes-versus-Vector:true"),
    "call.defaults": (1, "omitted-default:absent evaluate-in-callee-parameter-order"),
    "call.rest": (16, "positional-rest-Vector keyword-rest-Map empty-rest"),
    "callkw.rest": (16, "positional-rest-Vector keyword-rest-Map ordinary-binding-precedence"),
    "callmethod.rest": (16, "receiver-in-ordinary-slot-or-first-positional-rest-item"),
    "callmethodkw.rest": (16, "receiver-in-bind-order positional-rest-Vector keyword-rest-Map"),
    "callspread.rest": (16, "rest-parameters after-Vector-and-Map-unpack"),
    "callmethodspread.rest": (16, "receiver-first rest-parameters after-Vector-and-Map-unpack"),
    "defmethod.function-item": (16, "fn#decimal-function-index canonical-ascii-no-leading-zeroes"),
    "detach.defaults": (1, "default-binding-in-detached-frame"),
    "detach.rest": (16, "positional-rest-Vector keyword-rest-Map"),
    "detachkw.rest": (16, "ordinary-keyword-binding rest-Vector-and-Map"),
    "detachmethod.rest": (16, "receiver-first positional-rest-Vector keyword-rest-Map"),
    "detachmethodkw.rest": (16, "receiver-first ordinary-and-rest-binding"),
    "await.failed": (4, "failed:throw-at-await pending-can-fail mark-observed"),
    "detach.failed": (4, "uncaught-error:fail-task-Promise"),
    "detachkw.failed": (4, "uncaught-error:fail-task-Promise"),
    "detachmethod.failed": (4, "uncaught-error:fail-task-Promise"),
    "detachmethodkw.failed": (4, "uncaught-error:fail-task-Promise"),
    "enum.failed-promise": (4, "type=1 variant=2 field=error"),
    "enum.runtime-error": (4, "type=2 variant=error-kind field=message"),
    "loadtype.bytes": (17, "kind=1:primitive-code-8"),
    "native.atomic": (21, "transaction-refusal-table checked-ThreadError:in_atomic"),
}

# A section's encoding is inherited from SEC_*; version windows are recorded
# in shape tokens where a layout stops being valid before the current minor.
PAYLOADS = {
    "strings": (0, "count:varuint repeated(length:varuint,UTF-8-bytes) empty-text Unicode duplicate-entries"),
    "constants": (0, "count:varuint repeated(tag:u8,tag-specific-payload)"),
    "types": (0, "count:varuint user-only repeated(kind:u8,name:str,kind-specific-body)"),
    "types.struct": (0, "kind=0 field-count:varuint declaration-order-field-names:str*"),
    "types.enum": (0, "kind=1 variant-count:varuint declaration-order(name:str,field-count,field-names:str*)"),
    "types.implicit-legacy": (0, "minors=0..3 Option=0 Promise=1 user-indices-from-2"),
    "types.implicit-current": (4, "Option=0 Promise=1:includes-Failed RuntimeError=2 user-indices-from-3"),
    "natives": (0, "count:varuint repeated(name:str,arity:varuint) linker-validates-name-and-arity"),
    "functions": (0, "count:varuint entry:L slot-count:varuint param-count:varuint name:str? main:entry=0,param-count=0"),
    "code": (0, "count:varuint repeated(opcode:u8,operand-sequence) absolute-PCs"),
    "params": (1, "one-entry-per-function nparams:varuint repeated(name:str,flags:u8)"),
    "params.default": (1, "flags-bit=0 required-or-has-default minors=1..15:only-bit-0"),
    "params.rest-positional": (16, "flags-bit=1 no-default last-or-just-before-keyword-rest"),
    "params.rest-keyword": (16, "flags-bit=2 no-default last-parameter"),
    "handlers": (4, "count:varuint empty-or-ordered(start:L,end:L,target:L,slot:varuint)"),
    "handlers.selection": (4, "half-open-range first-match innermost-first same-frame-slot skip-nested-function-body"),
    "debug": (0, "file-count:varuint STRINGS-indices run-count:varuint ordered(pc-delta,file-index,line,column)"),
    "debug.positions": (0, "absolute-PC-from-deltas zero-or-positive-delta first-run-offset line=0:no-position 1-based-line-and-column"),
    "tests": (0, "count:varuint ordered(name:str,main-frame-slot:varuint,line:varuint) line=0:unknown"),
    "meta": (0, "optional encoder-introduced-in-1.14 function-count+fnmeta user-type-count+typemeta"),
    "meta.function": (0, "flags:u8 bit0:has-metadata doc:str? type-parameters:str* param-count+parammeta return-typeref throws"),
    "meta.param": (0, "type:typeref doc:str? default:u8 0:missing 1:nonconstant 2:constant+K"),
    "meta.throws": (0, "flag:u8 0:absent 1:clause+count+typerefs empty-clause-distinct-from-absent"),
    "meta.struct": (0, "doc:str? type-parameters:str* inherited-field-count repeated(typeref,doc:str?)"),
    "meta.enum": (0, "doc:str? type-parameters:str* inherited-variant-and-field-counts repeated(variant-doc:str?,field-typerefs)"),
    "meta.typeref-unknown": (0, "tag=0 no-payload"),
    "meta.typeref-named": (0, "tag=1 kind:u8 0:implicit-or-user-type-index 1:primitive-code index:varuint type-arguments:typeref*"),
    "meta.typeref-function": (0, "tag=2 parameters:typeref* returns:typeref throws"),
    "meta.typeref-param": (0, "tag=3 name:str"),
    "meta.typeref-self": (0, "tag=4 no-payload"),
    "meta.typeref-never": (0, "tag=5 no-payload"),
    "meta.typeref-trait": (0, "tag=6 name:str type-arguments:typeref*"),
    "meta.typeref-bytes": (17, "tag=1 kind=1 primitive-code=8"),
}

CONSTANT_PAYLOADS = {
    "none": "tag:u8 no-payload",
    "false": "tag:u8 no-payload",
    "true": "tag:u8 no-payload",
    "int": "tag:u8 signed-zigzag-LEB128 arbitrary-width signed-and-zero beyond-i64",
    "dec": "tag:u8 STRINGS-index plain-decimal-text signed fractional",
    "str": "tag:u8 STRINGS-index Unicode",
}


# The diagnostics themselves come from the decoder. Keep stable IDs at the
# level of the component that owns the checks, so message edits are detected
# without inventing and maintaining a second parser for individual errors.
DECODERS = {
    "header": (0, decode.decode),
    "truncated-bytes": (0, decode._Reader.bytes),
    "truncated-varuint": (0, leb128.read_varuint),
    "payload-consumption": (0, decode._check_consumed),
    "section-order": (0, decode._read_sections),
    "strings": (0, decode._parse_strings),
    "constants": (0, decode._parse_constants),
    "types": (0, decode._parse_types),
    "natives": (0, decode._parse_natives),
    "functions": (0, decode._parse_functions),
    "params": (1, decode._parse_params),
    "rest-flags": (16, decode._rest_flags),
    "operands": (0, decode._decode_operand),
    "code": (0, decode._parse_code),
    "decorate": (15, decode._validate_decorate),
    "keyword-names": (1, decode._validate_kwnames),
    "handlers": (4, decode._parse_handlers),
    "meta": (0, decode._parse_meta),
    "tests": (0, decode._parse_tests),
    "debug": (0, decode._parse_debug),
}

ADDITIONAL_CHECKS = {
    "header.newer-native-note": (0, "newer-minor names-unknown-NATIVES-if-readable plain-version-error-otherwise"),
    "section.unknown-optional": (0, "id=0x80..0xff unknown-id skip-length required-sections-first checked-truncation"),
    "types.integer-width": (0, "Python-arbitrary-varuint Rust-saturating-structural-varuint integer-constant-raw-groups"),
    "addresses.runtime": (0, "slot-range static-parent-reachability entry-PC-range function-param-slots"),
    "natives.link": (0, "unknown-native-or-wrong-declaration-arity refused-before-user-output"),
    "sharedget.link": (21, "invalid-mode>1 refused-before-user-output"),
}


def _diagnostic_shapes(function):
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    shapes = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call)
                and isinstance(node.exc.func, ast.Name) and node.exc.func.id == "MahcFormatError"):
            continue
        expression = node.exc.args[0]
        if isinstance(expression, ast.Constant):
            message = expression.value
        elif isinstance(expression, ast.JoinedStr):
            message = "".join(
                part.value if isinstance(part, ast.Constant) else "{value}" for part in expression.values
            )
        elif isinstance(expression, ast.Call) and isinstance(expression.func, ast.Name):
            message = f"delegates:{expression.func.id}"
        else:
            raise ValueError(f"{function.__name__}: unrecognized format-error message expression")
        shapes.append(re.sub(r"\s+", "_", message))
    return tuple(sorted(set(shapes)))


def _row(since, shape, encoding=None):
    return since, encoding, tuple(shape.split())


def _rust_diagnostics():
    """Classify Rust validation exits by function and message template."""
    source = (ROOT / RUST_DECODER).read_text(encoding="utf-8").split("#[cfg(test)]\nmod tests", 1)[0]
    declarations = re.finditer(
        r"^( *)(?:(?:pub +)?fn +(\w+)\b|impl(?:<[^>\n]+>)? +([^\n{]+)\{)",
        source, re.MULTILINE,
    )
    gates = {"parse_params": 1, "rest_flags": 16, "validate_decorate": 15,
             "validate_kwnames": 1, "parse_handlers": 4}
    owner = ""
    functions = []
    for declaration in declarations:
        indent, function, implementation = declaration.groups()
        if not indent:
            owner = function or implementation.split()[-1].split("<")[0]
        if function is None:
            continue
        path = f"{owner}.{function}" if indent else function
        close = re.compile(rf"^{indent}\}}", re.MULTILINE).search(source, declaration.end())
        functions.append((declaration.start(), close.start() if close else len(source), path, function))
    messages = {}
    for error in re.finditer(r"\berr\(\s*", source):
        containing = next((item for item in reversed(functions)
                           if item[0] <= error.start() < item[1]), None)
        if containing is None:
            raise ValueError(f"{RUST_DECODER}: unclassified error outside a function")
        _, _, path, function = containing
        argument = source[error.end():]
        literal = re.match(r'(?:format!\(\s*)?"((?:\\.|[^"\\])*)"', argument)
        delegate = re.match(r"(\w+)\(", argument)
        if literal:
            message = re.sub(r"\s+", "_", literal[1])
        elif delegate:
            message = f"delegates:{delegate[1]}"
        else:
            raise ValueError(f"{RUST_DECODER}::{path}: unclassified error expression")
        messages.setdefault((path, gates.get(function, 0)), set()).add(message)
    for (path, minor), templates in messages.items():
        yield f"decoding.rust.{path}", (minor, None, tuple(sorted(templates)))


def expected_rows():
    wire_kinds = {kind for _, operands in wire.OPCODES.values() for kind in operands}
    if set(OPERANDS) != wire_kinds:
        raise ValueError(f"unclassified operand kinds: {sorted(set(OPERANDS) ^ wire_kinds)}")
    if set(OPCODE_VARIANTS) != wire.OPCODES.keys():
        raise ValueError(f"unclassified opcode semantics: {sorted(set(OPCODE_VARIANTS) ^ wire.OPCODES.keys())}")
    sections = {name.removeprefix("SEC_").lower(): code
                for name, code in vars(wire).items() if name.startswith("SEC_")}
    if {name.split(".")[0] for name in PAYLOADS} != sections.keys():
        raise ValueError("unclassified section payloads")
    constants = {name.removeprefix("TAG_").lower(): code
                 for name, code in vars(wire).items() if name.startswith("TAG_")}
    if CONSTANT_PAYLOADS.keys() != constants.keys():
        raise ValueError("unclassified constant tag payloads")
    rows = {f"operand.{kind}": _row(since, shape) for kind, (since, shape) in OPERANDS.items()}
    for name, shape in OPCODE_VARIANTS.items():
        rows[f"variant.{name}"] = _row(wire.OPCODE_SINCE_MINOR.get(name, 0), shape, wire.OPCODES[name][0])
    for name, (since, shape) in VERSIONED_VARIANTS.items():
        opcode, _ = name.split(".", 1)
        if since < wire.OPCODE_SINCE_MINOR.get(opcode, 0) or since > wire.MINOR:
            raise ValueError(f"variant {name} has an invalid minor {since}")
        rows[f"variant.{name}"] = _row(since, shape, wire.OPCODES[opcode][0])
    for name, (since, shape) in PAYLOADS.items():
        rows[f"payload.{name}"] = _row(since, shape, sections[name.split(".")[0]])
    for name, shape in CONSTANT_PAYLOADS.items():
        rows[f"payload.constants.{name}"] = _row(0, shape, constants[name])
    for name, (since, function) in DECODERS.items():
        rows[f"decoding.{name}"] = since, None, _diagnostic_shapes(function)
    for name, (since, shape) in ADDITIONAL_CHECKS.items():
        rows[f"decoding.{name}"] = _row(since, shape)
    for identity, declaration in _rust_diagnostics():
        if identity in rows:
            raise ValueError(f"duplicate decoder function: {identity}")
        rows[identity] = declaration
    return rows


def references(identity):
    category, name = identity.split(".", 1)
    if category == "operand":
        return ["mah/bytecode/format.py::OPCODES", "mah/bytecode/decode.py::_decode_operand",
                "runtime/src/decode.rs::decode_one_instr"]
    if category == "variant":
        return ["mah/bytecode/format.py::OPCODES", "mah/code_interpreter.py",
                "runtime/src/vm/exec.rs", "docs/MAHC_FORMAT.md"]
    if category == "payload":
        section = name.split(".")[0]
        return [f"mah/bytecode/decode.py::_parse_{section}",
                f"runtime/src/decode.rs::parse_{section}", "docs/MAHC_FORMAT.md"]
    if name in DECODERS:
        function = DECODERS[name][1]
        path = function.__module__.replace(".", "/") + ".py"
        return [f"{path}::{function.__qualname__}", "runtime/src/decode.rs"]
    if name.startswith("rust."):
        return [f"{RUST_DECODER}::{name.removeprefix('rust.')}", "mah/bytecode/decode.py"]
    if name == "addresses.runtime":
        return ["mah/code_interpreter.py", "runtime/src/vm/exec.rs", "runtime/src/vm/value.rs"]
    if name.endswith(".link"):
        return ["mah/code_interpreter.py", "runtime/src/vm/link.rs", "docs/MAHC_FORMAT.md"]
    return ["mah/bytecode/decode.py", "runtime/src/decode.rs", "docs/MAHC_FORMAT.md"]


def reference_fixtures(identity):
    """Existing reference decoder and execution parity corpus families."""
    category, name = identity.split(".", 1)
    if name in {"decorate", "paramhooks"} or name.startswith("defmethod.function-item"):
        return ("tests.test_decorators.BytecodeTests", "tests.test_hooks")
    if name.startswith(("sharedget", "sharedset", "atomic", "retry")):
        return ("tests.test_bytecode.SharedOpcodeTests", "tests.test_threads.AtomicRuntimeTests")
    if name.startswith(("meta", "loadtype")):
        return ("tests.test_reflection",)
    if name.startswith("handlers"):
        return ("tests.test_bytecode.M25HandlersAndOpcodeTests",)
    if name.startswith("params") or name in {"rest-flags", "keyword-names"}:
        return ("tests.test_bytecode.ParamsAndKwargsBytecodeTests", "tests.test_kwargs")
    if category == "decoding":
        return ("tests.test_bytecode.LoaderValidationTests",)
    if category == "variant":
        return ("tests.test_bytecode",)
    return ("tests.test_bytecode.RoundTripTests",)


def decoder_fixtures(identity):
    category, name = identity.split(".", 1)
    test = "runtime-llvm/tests/wire.py::WireDecoderTests."
    if category in {"operand", "payload"} or (category == "variant" and "." not in name):
        return (test + "test_every_opcode_decodes_at_its_supported_version",)
    if name == "rust.parse_code":
        return (test + "test_every_version_gated_opcode_is_rejected_below_its_minimum",)
    if name in {"rust.validate_instr", "rust.validate_decorate", "rust.validate_kwnames"}:
        return (test + "test_operand_validation_errors_match_before_execution",)
    return ()
