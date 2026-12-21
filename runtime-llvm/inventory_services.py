"""Standard-library declarations and scheduler/service contract for P13.1."""

from functools import lru_cache
from pathlib import Path
import re

from mah.bytecode.format import NATIVE_ARITIES, NATIVE_SINCE_MINOR, OPCODES, OPCODE_SINCE_MINOR
from mah.compiler.ast_nodes import EnumDecl, FnExpr, FnType, ImplDecl, LetStmt, NamedType, StructDecl, TraitDecl
from mah.compiler.driver import compile_to_program
from mah.compiler.lexer import Lexer
from mah.compiler.parser import Parser
from mah.natives import NATIVES
from mah.preprocessor import preprocess
from mah.thread_runtime import ATOMIC_REFUSED_NATIVES


ROOT = Path(__file__).resolve().parents[1]
VM_SOURCE = ROOT / "runtime/src/vm"

# These are observable services and scheduling transitions that are not
# standalone extern declarations. Each row's version follows the wire
# operation or native it depends on.
CONTRACT = {
    "service.io.print": ("io.write", "values* sep? end? evaluate-before-output Printable stdout",
                         "mah/compiler/codegen.py::_gen_print", "mah/natives.py::_io_write",
                         "runtime/src/vm/natives.rs::io_write"),
    "service.io.input_legacy": ("io.input", "stdin digit-scan first-nondigit-consumed eof-before-digits",
                                "mah/natives.py::_io_input", "runtime/src/vm/natives.rs::io_input"),
    "service.io.input_prompt": ("io.read_line", "String-prompt stdout-flush Promise<String> fifo LF/CRLF EndOfInput",
                                "mah/natives.py::_io_read_line", "runtime/src/vm/natives.rs::io_read_line"),
    "scheduler.detach_eager": ("detach", "same-vm function/method expression positional/keyword run-until-suspension",
                               "mah/code_interpreter.py::_execute_with._exec", "runtime/src/vm/exec.rs::Vm::spawn_detached"),
    "scheduler.await": ("await", "non-Promise-error pending-suspend settled-result failed-rethrow waiter-order",
                        "mah/code_interpreter.py::_execute_with._exec", "runtime/src/vm/exec.rs::Vm::exec_one"),
    "scheduler.timer_queue": ("time.sleep_async", "milliseconds monotonic-deadline sequence-tiebreak blocks-or-detaches",
                              "mah/code_interpreter.py::_execute_with.schedule_timer",
                              "runtime/src/vm/exec.rs::Vm::schedule_timer"),
    "scheduler.timer_cancellation": ("time.cancel", "timer-Promise pending-remove leaves-unsettled keeps-alive=false",
                                     "mah/code_interpreter.py::_execute_with.cancel_timer",
                                     "runtime/src/vm/exec.rs::Vm::cancel_timer"),
    "scheduler.io_completion": ("io.read_line", "completion-queue ready-result-or-next-timer failure-mapping",
                                "mah/code_interpreter.py::_execute_with.next_event", "runtime/src/vm/exec.rs::Vm::next_event"),
    "scheduler.promise_settlement": ("promise.new", "pending settled/failed synchronous-resume second-settlement=false",
                                     "mah/runtime_values.py::PromiseInstance", "runtime/src/vm/exec.rs::Vm::resolve_promise",
                                     "runtime/src/vm/exec.rs::Vm::fail_promise"),
    "scheduler.unobserved_failure": ("detach", "failed-detached-task observed/unobserved shutdown-error",
                                     "mah/code_interpreter.py::_execute_with", "runtime/src/vm/exec.rs::Vm::run_main"),
    "scheduler.program_drain": ("time.sleep_async", "main-exit ready-queue pending-timers/io/live-jobs",
                                "mah/code_interpreter.py::_execute_with", "runtime/src/vm/exec.rs::Vm::run_main"),
    "scheduler.suspended_roots": ("await", "pending-Promise waiter-task captured-frame deferred-actions result/error",
                                  "mah/runtime_values.py::PromiseInstance", "runtime/src/vm/value.rs::PromiseData"),
    "concurrency.pool_lifecycle": ("thread.spawn", "workers capacity fifo-queue pending close/graceful/cancel join",
                                   "mah/thread_runtime.py::ThreadRuntime", "runtime/src/vm/thread.rs::ThreadRuntime"),
    "concurrency.job_submit": ("thread.submit", "detach(target) Thread.run snapshot-at-queue-time reply-Promise",
                               "mah/thread_runtime.py::ThreadRuntime.submit", "runtime/src/vm/thread.rs::submit"),
    "concurrency.snapshot": ("thread.submit", "global/frame/capture/method/decorator/hook/env graph aliases cycles",
                             "mah/thread_runtime.py::copy_values", "runtime/src/vm/thread.rs::Copier"),
    "concurrency.transfer": ("thread.submit", "job/message/error/ref copies identity cycles unsendable-Promise",
                             "mah/thread_runtime.py::copy_values", "runtime/src/vm/thread.rs::materialize"),
    "concurrency.deadlock": ("thread.join", "join/await cross-thread-cycle waiter graph weak/strong edges",
                             "mah/thread_runtime.py::ThreadRuntime.await_check", "runtime/src/vm/thread.rs::ThreadRuntime::await_check"),
    "concurrency.quiescence": ("thread.join", "all-vms-blocked no-producer wakes-stuck replies teardown",
                               "mah/thread_runtime.py::ThreadRuntime.check_quiescence",
                               "runtime/src/vm/thread.rs::RtState::check_quiescence"),
    "concurrency.thread_resources": ("thread.current", "id/name/cores stdin-queue line-buffer files sockets process-exit",
                                     "mah/thread_runtime.py::ThreadRuntime", "runtime/src/vm/thread.rs::ThreadRuntime"),
    "concurrency.semaphore": ("thread.semaphore_new", "acquire-queues try_acquire immediate release-overflow",
                              "mah/thread_runtime.py::ThreadRuntime.semaphore_acquire",
                              "runtime/src/vm/thread.rs::semaphore_acquire"),
    "concurrency.channel": ("thread.channel_new", "unbounded/bounded/rendezvous fifo copy close/drain try_recv",
                            "mah/thread_runtime.py::ThreadRuntime.channel_send", "runtime/src/vm/thread.rs::channel_send"),
    "concurrency.shared_slot_read": ("sharedget", "legacy-shared-slot read-copy working-alias versioned",
                                     "mah/thread_runtime.py::VmThreads.get", "runtime/src/vm/exec.rs::Vm::exec_one"),
    "concurrency.shared_slot_write": ("sharedset", "legacy-shared-slot outside-publish inside-buffer copied-value versioned",
                                      "mah/thread_runtime.py::VmThreads.set", "runtime/src/vm/exec.rs::Vm::exec_one"),
    "concurrency.ref": ("thread.ref_new", "allocation token sharing transaction-only get/set copied graph",
                        "mah/thread_runtime.py::ThreadRuntime.new_ref", "runtime/src/vm/thread.rs::ref_new",
                        "runtime/src/vm/thread.rs::ref_get", "runtime/src/vm/thread.rs::ref_set"),
    "concurrency.atomic_begin": ("atomicbegin", "fresh closure frame read-version nested inheritance",
                                 "mah/thread_runtime.py::VmThreads.begin", "runtime/src/vm/thread.rs::begin"),
    "concurrency.atomic_end": ("atomicend", "validate read-set publish copy-on-write conflict restarts",
                               "mah/thread_runtime.py::VmThreads.end", "runtime/src/vm/thread.rs::ThreadRuntime::tx_commit"),
    "concurrency.atomic_abort": ("atomicabort", "throw unwinds nesting discards writes rethrows releases exclusivity",
                                 "mah/thread_runtime.py::VmThreads.abort", "runtime/src/vm/thread.rs::abort"),
    "concurrency.atomic_retry": ("retry", "read-set watching recheck fifo wake no-reads/stuck teardown",
                                 "mah/thread_runtime.py::VmThreads.retry", "runtime/src/vm/thread.rs::ThreadRuntime::register_retry"),
    "concurrency.atomic_exclusive": ("atomicbegin", "retry-limit exclusive token starvation avoidance release",
                                     "mah/thread_runtime.py::ThreadRuntime._acquire_excl",
                                     "runtime/src/vm/thread.rs::ThreadRuntime::acquire_excl"),
    "concurrency.atomic_side_effects": ("atomicbegin", "detach/await denied implicit-call guard",
                                        "mah/thread_runtime.py::in_atomic", "runtime/src/vm/thread.rs::in_atomic"),
}

# File-level regressions are reference fixtures across all exported members.
# The generic stdlib runner handles the .test.mh fixtures in both VM modes.
SERVICE_FIXTURES = {
    "async": ("tests.test_async", "tests.test_stdlib"),
    "bytes": ("tests.test_bytes", "tests.test_stdlib"),
    "http": ("tests.test_http", "tests.test_http_server", "tests.test_tls_server", "tests.test_stdlib"),
    "io": ("tests.test_input", "tests.test_kwargs", "tests.test_traits"),
    "reflect": ("tests.test_reflection", "tests.test_stdlib"),
    "socket": ("tests.test_socket", "tests.test_tls_server", "tests.test_stdlib"),
    "thread": ("tests.test_threads", "tests.test_stdlib"),
}


def _type_shape(annotation, display_name):
    if annotation is None:
        return "_"
    if isinstance(annotation, NamedType):
        args = _type_list(annotation.args, display_name)
        name = display_name(annotation.name)
        return f"{name}<{args}>" if args else name
    if isinstance(annotation, FnType):
        args = _type_list(annotation.params, display_name)
        return f"fn({args})->{_type_shape(annotation.ret, display_name)}{_throws(annotation.throws, display_name)}"
    raise ValueError(f"unclassified stdlib type node: {type(annotation).__name__}")


def _type_list(types, display_name, sep=","):
    return sep.join(_type_shape(annotation, display_name) for annotation in types)


def _throws(types, display_name):
    if types is None:
        return ""
    return f"!{_type_list(types, display_name, sep='+') or 'never'}"


def _generics(parameters, display_name):
    parts = []
    for parameter in parameters:
        name = parameter.name
        if parameter.bounds:
            name += ":" + _type_list(parameter.bounds, display_name, sep="+")
        if parameter.default is not None:
            name += "=" + _type_shape(parameter.default, display_name)
        parts.append(name)
    return (f"generics={','.join(parts)}",) if parts else ()


def _signature(function, display_name):
    param_shapes = []
    for index, (name, annotation, default) in enumerate(zip(
        function.params, function.param_types, function.defaults, strict=True
    )):
        if function.rest & 2 and index == len(function.params) - 1:
            name = "**" + name
        if function.rest & 1 and index == len(function.params) - 1 - bool(function.rest & 2):
            name = "..." + name
        param_shapes.append(f"{name}{'?' if default is not None else ''}:{_type_shape(annotation, display_name)}")
    output = "->" + _type_shape(function.return_type, display_name)
    return (
        *_generics(function.type_params, display_name),
        f"params=({','.join(param_shapes)})",
        output + _throws(function.throws, display_name),
    )


def _export_shape(node, display_name):
    if isinstance(node, LetStmt):
        if isinstance(node.value, FnExpr) and node.is_decl:
            return ("fn", *_signature(node.value, display_name))
        return ("binding", _type_shape(node.type_ann, display_name))
    generics = _generics(node.type_params, display_name)
    if isinstance(node, StructDecl):
        fields = (
            f"{name}:{_type_shape(annotation, display_name)}"
            for name, annotation in zip(node.fields, node.field_types, strict=True)
        )
        return ("struct", *generics, f"fields=({','.join(fields)})")
    if isinstance(node, EnumDecl):
        variants = []
        for (name, fields), annotations in zip(node.variants, node.variant_field_types, strict=True):
            params = ",".join(
                f"{field}:{_type_shape(annotation, display_name)}"
                for field, annotation in zip(fields, annotations, strict=True)
            )
            variants.append(f"{name}({params})")
        return ("enum", *generics, f"variants=({','.join(variants)})")
    if isinstance(node, TraitDecl):
        return ("trait", *generics, f"methods=({','.join(method.name for method in node.methods)})")
    raise ValueError(f"unclassified stdlib export: {type(node).__name__}")


@lru_cache(maxsize=1)
def _rust_natives():
    registry_source = (VM_SOURCE / "link.rs").read_text(encoding="utf-8")
    registry = registry_source.split("fn native_by_name(", 1)[1].split("\npub enum ", 1)[0]
    entries = re.findall(r'^\s*"([^"]+)"\s*=>\s*Some\(\((\d+),\s*NativeFn::(\w+)\)\),', registry, re.MULTILINE)
    arities = {name: int(arity) for name, arity, _ in entries}
    if arities != NATIVE_ARITIES or len(entries) != len(arities):
        mismatches = sorted(name for name in arities.keys() | NATIVE_ARITIES.keys()
                            if arities.get(name) != NATIVE_ARITIES.get(name))
        raise ValueError(f"Rust native registry differs from the MAHC declarations: {', '.join(mismatches)}")
    dispatcher = (VM_SOURCE / "natives.rs").read_text(encoding="utf-8").split("pub fn call_native(", 1)[1]
    implementations = dict(re.findall(r"^\s*NativeFn::(\w+)\s*=>\s*([^\n]+)", dispatcher, re.MULTILINE))
    if implementations.keys() != {variant for _, _, variant in entries}:
        raise ValueError("Rust native registry differs from Rust call_native dispatch")
    paths = {}
    for name, _, variant in entries:
        expression = implementations[variant]
        dispatch = f"runtime/src/vm/natives.rs::call_native[NativeFn::{variant}]"
        call = re.match(r"(?:super::(\w+)::)?([a-z_]\w*)\(", expression)
        if call:
            module, function = call.groups()
            paths[name] = (dispatch, f"runtime/src/vm/{module or 'natives'}.rs::{function}")
        else:
            paths[name] = (dispatch,)
    return paths


def native_references(name):
    _, implementation = NATIVES[name]
    return (f"{implementation.__module__.replace('.', '/')}.py::{implementation.__qualname__}",
            *_rust_natives()[name])


def _module_rows(path):
    pp = preprocess(str(path))
    parser = Parser(Lexer(pp.text))
    nodes = [node for node in parser.parse_program() if pp.map_to_source(node.position)[0] == pp.entry_path]
    if pp.errors or parser.errors:
        raise ValueError(f"{path.name}: cannot inventory declarations: {pp.errors or parser.errors}")
    file_ref = path.relative_to(ROOT).as_posix()
    exported = pp.exported_names(pp.entry_path)
    export_nodes = [node for node in nodes if getattr(node, "name", None) in exported]
    if {node.name for node in export_nodes} != exported:
        raise ValueError(f"{path.name}: exported names without declaration rows")
    # The current compiler emits all functions in a module, even with no
    # callers. A composed API's MAHC floor is the emitted module's floor,
    # including dependencies. Individual externs use their own wire gates.
    module_minor = compile_to_program(target="release", preprocessed=pp).minor if exported else None
    module_stems = {index: Path(source).stem for source, index in pp.module_index.items()}

    def display_name(name):
        match = re.fullmatch(r"__mah_m(\d+)_(.+)", name)
        return f"std.{module_stems[int(match[1])]}.{match[2]}" if match else name

    def service(name, shape, reference):
        return f"service.{path.stem}.{name}", (module_minor, None, ("module-abi", *shape)), (reference,)

    for node in nodes:
        if isinstance(node, LetStmt) and isinstance(node.value, FnExpr) and node.value.native is not None:
            name = node.value.native
            if len(node.value.params) != NATIVE_ARITIES.get(name) or len(node.value.params) != NATIVES.get(name, (-1,))[0]:
                raise ValueError(f"{path.name}::{node.name}: native {name} has unknown or incompatible arity")
            visibility = "export" if node.name in exported else "internal"
            shape = (visibility, f"native={name}", *_signature(node.value, display_name))
            yield (f"extern.{path.stem}.{node.name}", (NATIVE_SINCE_MINOR.get(name, 0), None, shape),
                   (f"{file_ref}::{node.name}", *native_references(name)))

    for node in export_nodes:
        yield service(node.name, _export_shape(node, display_name), f"{file_ref}::{node.name}")
        if isinstance(node, TraitDecl):
            for method in node.methods:
                kind = "trait-required" if method.fn is None else "trait-default"
                yield service(f"{node.name}.{method.name}", (kind, *_signature(method, display_name)),
                              f"{file_ref}::{node.name}.{method.name}")

    for node in nodes:
        if not isinstance(node, ImplDecl) or node.type_name not in exported:
            continue
        trait_name = display_name(node.trait_name) if node.trait_name else "inherent"
        for method in node.methods:
            kind = "instance" if method.is_method else "static"
            name = f"{node.type_name}.{trait_name}.{method.name}"
            yield service(name, (kind, *_signature(method, display_name)), f"{file_ref}::{name}")


@lru_cache(maxsize=1)
def _contract_rows():
    rows = {}
    references = {}

    def add(identity, declaration, ref):
        if identity in rows:
            raise ValueError(f"duplicate stdlib inventory classification: {identity}")
        rows[identity], references[identity] = declaration, ref

    for path in sorted((ROOT / "mah/std").glob("*.mh")):
        if not path.name.endswith(".test.mh"):
            for entry in _module_rows(path):
                add(*entry)

    for identity, (gate, shapes, *ref) in CONTRACT.items():
        if gate in OPCODES:
            minor = OPCODE_SINCE_MINOR.get(gate, 0)
        elif gate in NATIVE_ARITIES:
            minor = NATIVE_SINCE_MINOR.get(gate, 0)
        else:
            raise ValueError(f"{identity}: unknown wire gate {gate}")
        add(identity, (minor, None, (gate, *shapes.split())), ref)

    atomic_refused = (VM_SOURCE / "thread.rs").read_text(encoding="utf-8")
    atomic_refused = atomic_refused.split("pub const ATOMIC_REFUSED_NATIVES:", 1)[1].split("];", 1)[0]
    if set(re.findall(r'"([^"]+)"', atomic_refused)) != ATOMIC_REFUSED_NATIVES:
        raise ValueError("Rust and Python atomic native refusal registries differ")
    for native in sorted(ATOMIC_REFUSED_NATIVES):
        minor = max(OPCODE_SINCE_MINOR["atomicbegin"], NATIVE_SINCE_MINOR.get(native, 0))
        add(f"concurrency.atomic_refused.{native}", (minor, None, (f"native={native}", "ThreadError.in_atomic")),
            ("mah/thread_runtime.py::ATOMIC_REFUSED_NATIVES",
             "runtime/src/vm/thread.rs::ATOMIC_REFUSED_NATIVES"))
    return rows, references


def expected_rows():
    return _contract_rows()[0].copy()


def references(identity):
    return list(_contract_rows()[1][identity])


def reference_fixtures(identity):
    category, module, *_ = identity.split(".")
    if category == "scheduler":
        return SERVICE_FIXTURES["async"]
    if category == "concurrency":
        return SERVICE_FIXTURES["thread"]
    if module == "io":
        return ("tests.test_io",)
    return SERVICE_FIXTURES.get(module, ("tests.test_stdlib",))
