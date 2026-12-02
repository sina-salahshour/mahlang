"""Contract declarations for Mah values, operators, methods, and reflection."""

import ast
import inspect
from pathlib import Path
import re

from mah import code_interpreter as python_vm
from mah.bytecode.format import (
    BUILTIN_TYPES, BUILTIN_TYPES_V4, NATIVE_METHOD_SINCE_MINOR, OPCODE_SINCE_MINOR,
)
from mah.compiler.ast_nodes import (
    EnumLit, ErrorNode, FnExpr, ImplDecl, LetStmt, MapLit, NamedType, StructDecl, StructLit, TraitDecl, VectorLit,
)
from mah.compiler.lexer import Lexer
from mah.compiler.parser import Parser
from mah.compiler.resolve import Resolver, _BUILTIN_FNS, _BUILTIN_TYPE_ARITY, _SYSTEM_TRAIT_ARITY
from mah.runtime_values import (
    BUILTIN_TYPE_NAMES, NONE_VALUE, PRIMITIVE_TYPE_NAMES, SYSTEM_TRAIT_NATIVE_TYPES, SYSTEM_TRAITS,
)

ROOT = Path(__file__).resolve().parents[1]
TYPE_SINCE = {"Vector": 3, "Map": 3, "RuntimeError": 4, "Type": 14, "Bytes": 17}
MAP_KEY = "String|Number|Bool"
SEQUENCE_INDEX = "Number|Range|FromRange|ToRange"
STRING_NEEDLE_METHODS = ("starts_with", "ends_with", "contains", "index_of")


def _row(since, shape, encoding=None):
    return since, encoding, tuple(shape.split())


def _default(value):
    if value is NONE_VALUE:
        return "none"
    if isinstance(value, str):
        return "utf8:" + value.encode("utf-8").hex()
    if isinstance(value, bool):
        return str(value).lower()
    raise ValueError(f"unclassified native method default: {value!r}")


def _python_method_table():
    # Execute just the production VM's initial registration block. The
    # callbacks are stored, so this needs neither a VM nor an I/O context.
    tree = ast.parse(inspect.getsource(python_vm._execute_with))
    body = tree.body[0].body
    start = next(i for i, stmt in enumerate(body) if isinstance(stmt, ast.AnnAssign)
                 and isinstance(stmt.target, ast.Name) and stmt.target.id == "method_table")
    end = next(i for i, stmt in enumerate(body) if i > start and isinstance(stmt, ast.Assign)
               and any(isinstance(target, ast.Name) and target.id == "ctx" for target in stmt.targets))
    scope = vars(python_vm).copy()
    exec(compile(ast.Module(body[start:end], type_ignores=[]), inspect.getsourcefile(python_vm), "exec"), scope)
    return scope["method_table"]


def _method_value_shapes(receiver, trait, name):
    if trait == "Printable":
        return "structural-format result=String"
    if trait in {"Index", "IndexAssign"}:
        if receiver == "Map":
            inputs = f"key:{MAP_KEY}"
            return f"{inputs} result=Any|none" if trait == "Index" else f"{inputs} value:Any result=none"
        item = {"String": "String", "Vector": "Any", "Bytes": "whole-Number[0..255]"}[receiver]
        if trait == "IndexAssign":
            return f"key:in-range-whole-Number value:{item} result=none"
        return f"key:{SEQUENCE_INDEX} item={item}|none slice={receiver}"
    return {
        "String": {
            "len": "code-point-count",
            "char_at": "i:nonnegative-in-range-whole-Number",
            "split": "sep:nonempty-String|none limit:nonnegative-whole-Number|none result=Vector<String>",
            "pad_start": "width:nonnegative-whole-Number fill:nonempty-String",
            "pad_end": "width:nonnegative-whole-Number fill:nonempty-String",
            "replace": "from:String to:String",
            "replace_all": "from:String to:String",
            **dict.fromkeys(STRING_NEEDLE_METHODS, "needle:String"),
            "repeat": "count:nonnegative-whole-Number",
            "lines": "result=Vector<String> CRLF LF",
            "parse_number": "result=Number|none",
            "to_bytes": "UTF-8",
        },
        "Function": {"arity": "declared-parameter-count including-defaults-and-rest"},
        "Vector": {
            "push": "value:Any result=none", "push_start": "value:Any result=none",
            "pop": "result=Any|none", "pop_start": "result=Any|none",
            "copy": "deep:truthiness shallow-or-recursive-alias-preserving",
            "join": "sep:String per-item-Printable",
        },
        "Map": {
            "has": f"key:{MAP_KEY}", "remove": f"key:{MAP_KEY} result=Any|none",
            "keys": f"result=Vector<{MAP_KEY}> insertion-order",
            "values": "result=Vector<Any> insertion-order",
            "copy": "deep:truthiness shallow-or-recursive-alias-preserving",
        },
        "Bytes": {
            "push": "value:whole-Number[0..255] result=none", "extend": "other:Bytes result=none",
            "pop": "result=Number|none", "to_vector": "result=Vector<Number>",
            "to_text": "strict-UTF-8 result=Option<String>",
            "to_text_lossy": "lossy-UTF-8 replacement=U+FFFD",
            "to_hex": "lowercase-hex", "to_base64": "standard-base64-padded",
            "index_of": "needle:Bytes result=Option<Number>",
        },
    }[receiver].get(name, "")


def _method_rows():
    rows = {}
    resolver = Resolver()
    resolved = set()
    for receiver, methods in resolver.impls.items():
        resolved.update((receiver, "inherent", name) for name, info in methods["inherent"].items()
                        if info["native"])
        resolved.update((receiver, trait, name) for trait, members in methods["traits"].items()
                        for name, info in members.items() if info["native"])
    registered = set()
    for (receiver, name), entry in _python_method_table().items():
        targets = {**entry["traits"]}
        if entry["inherent"] is not None:
            targets["inherent"] = entry["inherent"]
        for trait, (method, is_method) in targets.items():
            key = (receiver, trait, name)
            registered.add(key)
            methods = resolver.impls[receiver]
            signature = methods["inherent"][name] if trait == "inherent" else methods["traits"][trait][name]
            if not (is_method and signature["is_method"] and signature["param_names"][0] == "self"
                    and signature["params"] == len(signature["param_names"])
                    == 1 + method.arity + len(method.optional)):
                raise ValueError(f"{key}: resolver and Python runtime method signatures differ")
            params = signature["param_names"][1:]
            options = tuple(option for option, _ in method.optional)
            if tuple(params[method.arity:]) != options:
                raise ValueError(f"{key}: resolver and Python runtime optional names differ")
            version = TYPE_SINCE.get(receiver, 0)
            if trait in {"Index", "IndexAssign"}:
                version = max(version, 3)
            elif trait == "inherent":
                version = max(version, 2, NATIVE_METHOD_SINCE_MINOR.get(name, 0))
            # The encoder gate is keyed by name, but Bytes.index_of was
            # introduced with Bytes and has a different signature.
            shapes = [f"receiver={receiver}", f"dispatch={trait}", f"positional={method.arity}"]
            shapes.extend(f"required={param}" for param in params[:method.arity])
            shapes.extend(f"optional={param}={_default(default)}" for param, default in method.optional)
            shapes.append(f"returns={signature['return_hint'] or 'Unknown'}")
            shapes.extend(_method_value_shapes(receiver, trait, name).split())
            if key == ("RuntimeError", "Printable", "to_string"):
                shapes.append("rust-reference=unregistered")
            rows["method." + ".".join(key)] = version, None, tuple(shapes)
    if resolved != registered:
        raise ValueError(f"resolver and Python runtime method registrations differ: {sorted(resolved ^ registered)}")
    if set(NATIVE_METHOD_SINCE_MINOR) - {name for _, _, name in registered} != {"to_number"}:
        raise ValueError("encoder-gated method names differ from the native table and prelude to_number")
    return rows


# The static annotations and primitive codes are separate from dispatch
# names. For example, None has a primitive Type code but none dispatches
# as Option, and Function is not available as a bare type annotation.
VALUE_SHAPES = {
    "Number": "Decimal precision=28 equality=numeric map-key false=zero",
    "String": "Unicode-code-points immutable equality=content map-key false=empty",
    "Bool": "true false equality=value map-key",
    "Function": "closure defining-frame function-index item-identity-since=16 equality=identity",
    "Option": "none-singleton some(value) equality=identity none-is-false",
    "Promise": "Pending Settled(value) Failed(error)-since=4 scheduler-backed equality=identity",
    "Vector": "ordered mutable aliases equality=identity always-truthy",
    "Map": "insertion-order mutable aliases key=String|Number|Bool equality=identity always-truthy",
    "RuntimeError": "enum-index=2 message thrown-at equality=identity",
    "Type": "kind index immutable equality=kind-and-index",
    "Bytes": "whole-number=0..255 ordered mutable aliases equality=content always-truthy",
}

RUST_VALUE_SHAPES = {
    "Struct": (0, "declared-type named-fields mutable aliases equality=identity thrown-at-since=4"),
    "Enum": (0, "declared-type variant named-fields mutable aliases equality=identity thrown-at-since=4"),
    "RefToken": (22, "opaque-thread-reference identity equality=token nonserializable"),
    "Absent": (1, "internal-default-argument-sentinel distinct-from-none consumed-by-jmpset"),
}
RUST_VALUE_NAMES = {
    "None": "Option", "Bool": "Bool", "Number": "Number", "Str": "String", "Function": "Function",
    "Promise": "Promise", "Vector": "Vector", "Map": "Map", "Type": "Type", "Bytes": "Bytes",
    **{name: name for name in RUST_VALUE_SHAPES},
}


def _builtin_rows():
    rows = {
        f"builtin.value.{name}": _row(TYPE_SINCE.get(name, 0), VALUE_SHAPES[name])
        for name in BUILTIN_TYPE_NAMES
    }
    source = (ROOT / "runtime/src/vm/value.rs").read_text(encoding="utf-8")
    rust_enum = source.split("pub enum Value {", 1)[1].split("\n}", 1)[0]
    rust_variants = set(re.findall(r"^    (\w+)[(,]", rust_enum, re.MULTILINE))
    if rust_variants != RUST_VALUE_NAMES.keys():
        raise ValueError(f"Rust Value variants differ from the catalog mapping: {sorted(rust_variants ^ RUST_VALUE_NAMES.keys())}")
    rows.update({f"builtin.value.{name}": _row(*variant) for name, variant in RUST_VALUE_SHAPES.items()})
    rows.update({
        f"builtin.annotation.{name}": _row(TYPE_SINCE.get(name, 0), f"type-arguments={arity} source-only")
        for name, arity in _BUILTIN_TYPE_ARITY.items()
    })
    rows.update({
        f"builtin.primitive.{name}": _row(max(14, TYPE_SINCE.get(name, 0)), f"loadtype kind=1 code={i}", i)
        for i, name in enumerate(PRIMITIVE_TYPE_NAMES)
    })
    old = dict(BUILTIN_TYPES)
    for index, (name, variants) in enumerate(BUILTIN_TYPES_V4):
        rows[f"builtin.enum.{name}"] = _row(0 if name in old else 4, f"implicit-type-index={index}", index)
        for ordinal, (variant, fields) in enumerate(variants):
            since = 0 if (variant, fields) in old.get(name, ()) else 4
            rows[f"builtin.variant.{name}.{variant}"] = (
                since, ordinal, (f"type-index={index}", f"variant-index={ordinal}", *(f"field={f}" for f in fields))
            )
    for trait, methods in SYSTEM_TRAITS.items():
        since = 0 if trait == "Printable" else 3
        receivers = "|".join(SYSTEM_TRAIT_NATIVE_TYPES[trait])
        rows[f"builtin.trait.{trait}"] = _row(
            since, f"type-arguments={_SYSTEM_TRAIT_ARITY[trait]} native-receivers={receivers}"
        )
        for name, params in methods.items():
            rows[f"builtin.trait.{trait}.{name}"] = _row(since, " ".join(params))
    return rows


OPERANDS = {
    "add": "Number+Number String+Any Any+String Bytes+Bytes-since=17 TypeMismatch",
    "sub": "Number-Number TypeMismatch",
    "mul": "Number*Number String*whole-Number whole-Number*String nonpositive-repeat-is-empty TypeMismatch",
    "div": "Number/Number Decimal DivisionByZero TypeMismatch",
    "idiv": "Number//Number truncate-toward-zero DivisionByZero TypeMismatch",
    "mod": "Number%Number dividend-sign DivisionByZero TypeMismatch",
    "pow": "Number**Number Decimal DivisionByZero TypeMismatch",
    "eq": "scalar-value aggregate-identity Type-kind-and-index-since=14 Bytes-content-since=17 mixed-false",
    "neq": "inverse-of-equality",
    "lt": "Number Number or String String TypeMismatch",
    "le": "Number Number or String String TypeMismatch",
    "gt": "Number Number or String String TypeMismatch",
    "ge": "Number Number or String String TypeMismatch",
    "and": "Any Any eager Boolean-truthiness",
    "or": "Any Any eager Boolean-truthiness",
    "neg": "Number Decimal TypeMismatch",
    "not": "Any Boolean-truthiness",
}
EXTRA_OPERATORS = {
    "range": (2, "closed half-open lower-only upper-only inclusive-upper Range prelude"),
    "index": (3, "receiver key Index.index trait-dispatch"),
    "index_assign": (3, "receiver key value IndexAssign.index_assign trait-dispatch"),
}


def _operator_rows():
    tree = ast.parse(inspect.getsource(python_vm._link_instr))
    binary = next(node for node in ast.walk(tree) if isinstance(node, ast.Compare)
                  and isinstance(node.left, ast.Name) and node.left.id == "op"
                  and isinstance(node.ops[0], ast.In))
    declared = set(ast.literal_eval(binary.comparators[0])) | {"neg", "not"}
    if declared != OPERANDS.keys():
        raise ValueError(f"VM operators differ from the catalog: {sorted(declared ^ OPERANDS.keys())}")
    return {
        **{f"operator.{name}": _row(OPCODE_SINCE_MINOR.get(name, 0), OPERANDS[name]) for name in declared},
        **{f"operator.{name}": _row(*variant) for name, variant in EXTRA_OPERATORS.items()},
    }


DISPATCH = {
    "register_inherent": (0, "defmethod type name closure is_method"),
    "register_trait": (0, "defmethod type trait name closure is_method"),
    "register_item": (16, "defmethod canonical-fn#N-key identity closure"),
    "register_replace": (0, "last-definition-of-type-trait-name-wins"),
    "inherent": (0, "unqualified inherent-before-traits"),
    "single_trait": (0, "unqualified single-trait-target"),
    "ambiguous_trait": (0, "unqualified multiple-trait-targets NoSuchMethod"),
    "qualified_trait": (0, "trait-specific no-inherent-fallback"),
    "missing_trait": (0, "qualified absent-target NoSuchMethod"),
    "missing_method": (0, "unqualified absent-target NoSuchMethod"),
    "static_path": (0, "type-path or trait-path explicit-receiver or static-callee"),
    "static_instance_error": (0, "non-method-target receiver-call NoSuchMethod"),
    "callable_field": (0, "struct-or-enum-field absent-or-static-target no-implicit-receiver"),
    "noncallable_field": (0, "struct-or-enum-field non-function NoSuchMethod"),
    "function_item": (16, "fn#identity first Function fallback trait-qualified-or-unqualified"),
    "native": (0, "receiver positional required optional return-register"),
    "closure": (0, "receiver first-positional fresh-frame return-register"),
    "keyword": (1, "receiver positional named default binding"),
    "spread": (14, "receiver positional=Vector keyword=Map left-to-right binding"),
    "rest_receiver": (16, "receiver first-item-of-rest-vector"),
    "detach": (0, "method closure new-task Promise native immediate-settlement"),
    "detach_keyword": (1, "method keyword binding Promise"),
    "trait_default": (0, "trait body as registered fallback static-receiver-resolution"),
    "printable": (0, "optional Printable override structural-fallback recursive-format"),
}

DECORATORS = {
    "startup": (15, "evaluate once declaration/source-order prior-to-module-statements"),
    "function": (15, "decorate kind=0 function-index source-order"),
    "parameter": (15, "decorate kind=1 function-index parameter-index source-order"),
    "type": (15, "decorate kind=2 declared-type-index source-order"),
    "field": (15, "decorate kind=3 struct-type-index field-index source-order"),
    "variant": (15, "decorate kind=4 enum-type-index variant-index source-order"),
    "function_identity": (16, "adopt original-function-index original-defining-frame"),
    "retain_metadata": (16, "wrapper retains source signature parameter-hooks decorators"),
    "function_hook_order": (16, "WrapFn innermost-first setup replacement-must-be-function"),
    "parameter_hook_order": (16, "WrapParam after-binding/default before-body transform-or-throw"),
    "struct_hook_order": (16, "WrapStruct after-fields literal-or-reflect-construction replace-or-throw"),
    "field_hook_order": (16, "WrapField construction-or-assignment transform-or-throw"),
    "item_traits": (16, "function identity item-trait lookup and reflection"),
    "parameter_hook_entry": (16, "paramhooks function-index parameter-index"),
}


def _type_spelling(annotation):
    if annotation is None:
        return "Unknown"
    if not isinstance(annotation, NamedType):
        raise ValueError("reflect API added a non-named signature type")
    args = ",".join(_type_spelling(arg) for arg in annotation.args)
    return f"{annotation.name}<{args}>" if args else annotation.name


def _source_signature(decl):
    tokens = []
    fn = getattr(decl, "fn", decl)
    for name, annotation, default in zip(
        decl.params, decl.param_types, getattr(fn, "defaults", [None] * len(decl.params)), strict=True
    ):
        param = f"{name}:{_type_spelling(annotation)}"
        if isinstance(default, VectorLit) and not default.items:
            param += "=[]"
        elif isinstance(default, MapLit) and not default.pairs:
            param += "=[:]"
        elif isinstance(default, EnumLit) and default.type_name == "Option" and default.variant == "none":
            param += "=none"
        elif isinstance(default, StructLit) and not default.fields:
            param += f"={default.type_name}{{}}"
        elif default is not None:
            raise ValueError(f"reflect API {decl.name} has an unclassified default")
        tokens.append(param)
    tokens.append(f"returns={_type_spelling(decl.return_type)}")
    tokens.extend(f"throws={_type_spelling(kind)}" for kind in decl.throws or ())
    return tuple(tokens)


BUILTIN_FNS = {
    "sin": (0, "Number returns=Number native=math.sin"),
    "cos": (0, "Number returns=Number native=math.cos"),
    "input": (10, 'optional=prompt=utf8: returns=String throws=EndOfInput native=io.read_line await'),
}
SYNTAX_FNS = {
    "print": (0, "variadic optional=sep=utf8:20 optional=end=utf8:0a native=io.print|io.write returns=None"),
    "sleep_async": (0, "milliseconds:Number native=time.sleep_async returns=Promise"),
}
PRELUDE_SINCE = {
    "EndOfInput": 10, "Error": 4, "ThreadError": 21, "NumberParseError": 6, "ToNumber": 6,
    **dict.fromkeys(("Range", "FromRange", "ToRange", "RangeIterator", "FromRangeIterator",
                     "StringIterator", "Iterator", "Iterable"), 2),
    **dict.fromkeys(("__NoInitial", "__Iter", "Mapped", "MappedIterator", "Filtered", "FilteredIterator",
                     "Skipped", "SkippedIterator", "Taken", "TakenIterator", "VectorIterator", "MapEntry"), 3),
}


def _prelude_rows():
    if BUILTIN_FNS.keys() != _BUILTIN_FNS:
        raise ValueError(f"resolver builtin functions differ from catalog: {sorted(BUILTIN_FNS.keys() ^ _BUILTIN_FNS)}")
    rows = {f"builtin.function.{name}": _row(*variant) for name, variant in (BUILTIN_FNS | SYNTAX_FNS).items()}
    path = ROOT / "mah/std/prelude.mh"
    source = path.read_text(encoding="utf-8")
    known_prelude_types = set()
    for decl in Parser(Lexer(source)).parse_program():
        if isinstance(decl, ErrorNode):
            raise ValueError(f"cannot parse {path}: {decl}")
        if isinstance(decl, StructDecl):
            known_prelude_types.add(decl.name)
            fields = (
                f"field={name}:{_type_spelling(annotation)}"
                for name, annotation in zip(decl.fields, decl.field_types, strict=True)
            )
            parts = (f"type-arguments={len(decl.type_params)}", *fields)
            rows[f"builtin.prelude-type.{decl.name}"] = _row(PRELUDE_SINCE[decl.name], " ".join(parts))
        if isinstance(decl, TraitDecl):
            known_prelude_types.add(decl.name)
            since = PRELUDE_SINCE[decl.name]
            rows[f"builtin.prelude-trait.{decl.name}"] = _row(since, f"type-arguments={len(decl.type_params)}")
            for method in decl.methods:
                body = "required" if method.fn is None else "default-body"
                method_since = max(since, 3) if method.name == "reduce" else since
                rows[f"builtin.prelude-trait.{decl.name}.{method.name}"] = (
                    method_since, None, (body, *_source_signature(method))
                )
        if isinstance(decl, ImplDecl):
            trait = decl.trait_name or "inherent"
            target_since = max(TYPE_SINCE.get(decl.type_name, 0), PRELUDE_SINCE.get(decl.type_name, 0))
            since = max(target_since, PRELUDE_SINCE.get(trait, 0))
            for method in decl.methods:
                method_since = 4 if (decl.type_name, method.name) == ("Option", "unwrap") else since
                dispatch = "receiver" if method.is_method else "static"
                rows[f"dispatch.prelude.{decl.type_name}.{trait}.{method.name}"] = (
                    method_since, None, (dispatch, *_source_signature(method))
                )
    if known_prelude_types != PRELUDE_SINCE.keys():
        raise ValueError(f"prelude type version table differs: {sorted(known_prelude_types ^ PRELUDE_SINCE.keys())}")
    return rows


def _reflection_rows():
    rows = {f"decorator.{name}": _row(*variant) for name, variant in DECORATORS.items()}
    path = ROOT / "mah/std/reflect.mh"
    source = path.read_text(encoding="utf-8")
    # export is handled by the preprocessor, not the parser. Keep offsets so
    # exported declarations can be identified on the original source.
    stripped = re.sub(r"^export (?=\w)", " " * len("export "), source, flags=re.MULTILINE)
    for decl in Parser(Lexer(stripped)).parse_program():
        if isinstance(decl, ErrorNode):
            raise ValueError(f"cannot parse {path}: {decl}")
        if source[max(0, decl.position - len("export ")):decl.position] != "export ":
            continue
        if isinstance(decl, LetStmt) and isinstance(decl.value, FnExpr):
            # The fields/variant natives predate the public reflect module.
            since = 16 if decl.name == "find" else 14
            rows[f"reflection.{decl.name}"] = since, None, _source_signature(decl.value)
        elif isinstance(decl, TraitDecl):
            for method in decl.methods:
                rows[f"decorator.{decl.name}.{method.name}"] = 16, None, _source_signature(method)
    return rows


def expected_rows():
    return {
        **_builtin_rows(),
        **_operator_rows(),
        **_method_rows(),
        **_prelude_rows(),
        **{f"dispatch.{name}": _row(*variant) for name, variant in DISPATCH.items()},
        **_reflection_rows(),
    }


def references(identity):
    category = identity.split(".", 1)[0]
    if category == "method":
        rust = ("runtime/src/vm/exec.rs::build_initial_method_table (RuntimeError unregistered)"
                if identity == "method.RuntimeError.Printable.to_string"
                else "runtime/src/vm/exec.rs::build_initial_method_table")
        return ["mah/compiler/resolve.py::Resolver", "mah/code_interpreter.py::_execute_with", rust,
                "runtime/src/vm/methods.rs::NativeMethodKind"]
    if identity.startswith(("dispatch.prelude.", "builtin.prelude-")):
        return ["mah/std/prelude.mh", "mah/compiler/resolve.py::Resolver"]
    return {
        "builtin": ["mah/runtime_values.py", "mah/bytecode/format.py", "mah/compiler/resolve.py",
                    "runtime/src/vm/value.rs::Value", "runtime/src/decode.rs"],
        "operator": ["mah/compiler/parser.py", "mah/code_interpreter.py::_execute_with", "runtime/src/vm/exec.rs"],
        "dispatch": ["mah/code_interpreter.py::_execute_with", "mah/compiler/resolve.py::Resolver",
                     "runtime/src/vm/exec.rs::Vm::find_method"],
        "reflection": ["mah/std/reflect.mh", "mah/reflect_natives.py", "runtime/src/vm/reflect.rs"],
        "decorator": ["mah/compiler/codegen.py", "mah/std/reflect.mh", "mah/reflect_natives.py",
                      "runtime/src/vm/reflect.rs"],
    }[category]


def reference_fixtures(identity):
    category, item = identity.split(".", 1)
    if category == "method":
        receiver = item.split(".", 1)[0]
        return {
            "String": ("tests.test_string_methods", "tests.test_traits"),
            "Bytes": ("tests.test_bytes",),
        }.get(receiver, ("tests.test_traits", "tests.test_stdlib"))
    if identity.startswith(("dispatch.prelude.", "builtin.prelude-")):
        return ("tests.test_traits", "tests.test_stdlib")
    return {
        "builtin": ("tests.test_bytecode", "tests.test_reflection", "tests.test_enums"),
        "operator": ("tests.test_operators", "tests.test_bytes"),
        "dispatch": ("tests.test_traits", "tests.test_traits_m13", "tests.test_reflection"),
        "reflection": ("tests.test_reflection",),
        "decorator": ("tests.test_decorators",),
    }[category]
