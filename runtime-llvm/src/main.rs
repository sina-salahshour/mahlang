//! Standalone LLVM runtime for Mah bytecode.

#[cfg(not(all(target_os = "linux", target_arch = "x86_64")))]
compile_error!("mah-llvm currently targets Linux x86-64");

#[cfg(feature = "aot-runner")]
mod aot;
mod native;
#[cfg(feature = "jit")]
mod orc;

#[cfg(any(
    all(feature = "jit", feature = "aot-runner"),
    not(any(feature = "jit", feature = "aot-runner"))
))]
compile_error!("choose exactly one LLVM runtime mode");
mod abi;
mod call;
mod heap;
mod value;

use std::ffi::OsStr;
use std::io::{self, Write};
use std::os::unix::process::CommandExt;
use std::process::{Command, ExitCode};

use mah_vm::decode::{Addr, Const, Program, RawInstr};
use mah_vm::{bundle, decode};

use abi::StringMethod;
use call::Arguments;
use heap::Heap;
use native::{Backend, Binary, matches_range};
use value::{Scalar, ScalarValue, scalar_roots};

#[derive(Clone, Copy)]
enum Coverage {
    Driver,
    Function,
    Partial,
    Unsupported,
}

impl Coverage {
    fn label(self) -> &'static str {
        match self {
            Self::Driver => "driver",
            Self::Function => "function subset",
            Self::Partial => "partial",
            Self::Unsupported => "unsupported",
        }
    }
}

/// Exhaustive by design. A new MAHC instruction must be classified here
/// before the LLVM coverage report compiles.
fn instruction_coverage(instruction: &RawInstr) -> (&'static str, Coverage) {
    use Coverage::*;
    let coverage = match instruction {
        RawInstr::Halt => ("halt", Driver),
        RawInstr::Move { .. } => ("move", Function),
        RawInstr::Loadk { .. } => ("loadk", Function),
        RawInstr::Jmp { .. } => ("jmp", Function),
        RawInstr::Jmpf { .. } => ("jmpf", Function),
        RawInstr::Jmpset { .. } => ("jmpset", Partial),
        RawInstr::BinOp { .. } => ("binop", Partial),
        RawInstr::Neg { .. } => ("neg", Partial),
        RawInstr::Not { .. } => ("not", Function),
        RawInstr::Closure { .. } => ("closure", Driver),
        RawInstr::Call { .. } => ("call", Partial),
        RawInstr::CallKw { .. } => ("callkw", Partial),
        RawInstr::Ret { .. } => ("ret", Function),
        RawInstr::Retval { .. } => ("retval", Driver),
        RawInstr::CallMethod { .. } => ("callmethod", Partial),
        RawInstr::CallMethodKw { .. } => ("callmethodkw", Unsupported),
        RawInstr::CallSpread { .. } => ("callspread", Partial),
        RawInstr::CallMethodSpread { .. } => ("callmethodspread", Unsupported),
        RawInstr::Spread { .. } => ("spread", Partial),
        RawInstr::LoadType { .. } => ("loadtype", Unsupported),
        RawInstr::Decorate { .. } => ("decorate", Unsupported),
        RawInstr::ParamHooks { .. } => ("paramhooks", Unsupported),
        RawInstr::SharedGet { .. } => ("sharedget", Unsupported),
        RawInstr::SharedSet { .. } => ("sharedset", Unsupported),
        RawInstr::AtomicBegin => ("atomicbegin", Unsupported),
        RawInstr::AtomicEnd => ("atomicend", Unsupported),
        RawInstr::AtomicAbort => ("atomicabort", Unsupported),
        RawInstr::Retry => ("retry", Unsupported),
        RawInstr::Defmethod { .. } => ("defmethod", Unsupported),
        RawInstr::Detach { .. } => ("detach", Unsupported),
        RawInstr::DetachKw { .. } => ("detachkw", Unsupported),
        RawInstr::DetachMethod { .. } => ("detachmethod", Unsupported),
        RawInstr::DetachMethodKw { .. } => ("detachmethodkw", Unsupported),
        RawInstr::Await { .. } => ("await", Unsupported),
        RawInstr::Struct { .. } => ("struct", Driver),
        RawInstr::Enum { .. } => ("enum", Partial),
        RawInstr::GetField { .. } => ("getfield", Driver),
        RawInstr::SetField { .. } => ("setfield", Driver),
        RawInstr::MatchStruct { .. } => ("matchstruct", Partial),
        RawInstr::MatchEnum { .. } => ("matchenum", Partial),
        RawInstr::MatchFail => ("matchfail", Unsupported),
        RawInstr::MatchRange { .. } => ("matchrange", Partial),
        RawInstr::Vector { .. } => ("vector", Partial),
        RawInstr::Map { .. } => ("map", Partial),
        RawInstr::DeferPush => ("deferpush", Unsupported),
        RawInstr::DeferAdd { .. } => ("deferadd", Unsupported),
        RawInstr::DeferPeek { .. } => ("deferpeek", Unsupported),
        RawInstr::DeferPop { .. } => ("deferpop", Unsupported),
        RawInstr::DeferScopePop => ("deferscopepop", Unsupported),
        RawInstr::MatchType { .. } => ("matchtype", Partial),
        RawInstr::DeferDepth { .. } => ("deferdepth", Unsupported),
        RawInstr::DeferAbove { .. } => ("deferabove", Unsupported),
        RawInstr::Throw { .. } => ("throw", Unsupported),
        RawInstr::Native { .. } => ("native", Partial),
    };
    coverage
}

const INSTRUCTION_CATALOG: &[(&str, Coverage)] = &[
    ("halt", Coverage::Driver),
    ("move", Coverage::Function),
    ("loadk", Coverage::Function),
    ("jmp", Coverage::Function),
    ("jmpf", Coverage::Function),
    ("jmpset", Coverage::Partial),
    ("binop", Coverage::Partial),
    ("neg", Coverage::Partial),
    ("not", Coverage::Function),
    ("closure", Coverage::Driver),
    ("call", Coverage::Partial),
    ("callkw", Coverage::Partial),
    ("ret", Coverage::Function),
    ("retval", Coverage::Driver),
    ("callmethod", Coverage::Partial),
    ("callmethodkw", Coverage::Unsupported),
    ("callspread", Coverage::Partial),
    ("callmethodspread", Coverage::Unsupported),
    ("spread", Coverage::Partial),
    ("loadtype", Coverage::Unsupported),
    ("decorate", Coverage::Unsupported),
    ("paramhooks", Coverage::Unsupported),
    ("sharedget", Coverage::Unsupported),
    ("sharedset", Coverage::Unsupported),
    ("atomicbegin", Coverage::Unsupported),
    ("atomicend", Coverage::Unsupported),
    ("atomicabort", Coverage::Unsupported),
    ("retry", Coverage::Unsupported),
    ("defmethod", Coverage::Unsupported),
    ("detach", Coverage::Unsupported),
    ("detachkw", Coverage::Unsupported),
    ("detachmethod", Coverage::Unsupported),
    ("detachmethodkw", Coverage::Unsupported),
    ("await", Coverage::Unsupported),
    ("struct", Coverage::Driver),
    ("enum", Coverage::Partial),
    ("getfield", Coverage::Driver),
    ("setfield", Coverage::Driver),
    ("matchstruct", Coverage::Partial),
    ("matchenum", Coverage::Partial),
    ("matchfail", Coverage::Unsupported),
    ("matchrange", Coverage::Partial),
    ("vector", Coverage::Partial),
    ("map", Coverage::Partial),
    ("deferpush", Coverage::Unsupported),
    ("deferadd", Coverage::Unsupported),
    ("deferpeek", Coverage::Unsupported),
    ("deferpop", Coverage::Unsupported),
    ("deferscopepop", Coverage::Unsupported),
    ("matchtype", Coverage::Partial),
    ("deferdepth", Coverage::Unsupported),
    ("deferabove", Coverage::Unsupported),
    ("throw", Coverage::Unsupported),
    ("native", Coverage::Partial),
];

fn print_coverage(program: &Program) {
    use std::collections::BTreeMap;
    let mut counts = BTreeMap::<&'static str, usize>::new();
    for instruction in &program.code {
        let (name, coverage) = instruction_coverage(instruction);
        debug_assert_eq!(
            INSTRUCTION_CATALOG
                .iter()
                .find(|(catalog_name, _)| *catalog_name == name)
                .map(|(_, catalog_coverage)| catalog_coverage.label()),
            Some(coverage.label())
        );
        *counts.entry(name).or_default() += 1;
    }
    println!("coverage\tstatus\topcode\tcount");
    for (name, coverage) in INSTRUCTION_CATALOG {
        let count = counts.get(name).copied().unwrap_or_default();
        let status = coverage.label();
        println!("{status}\t{name}\t{count}");
    }
    println!("\nnative\tstatus\tname\tarity");
    for native in &program.natives {
        let name = &program.strings[native.name];
        let status = if native.arity == 1 && matches!(name.as_str(), "io.write" | "io.print") {
            "driver"
        } else {
            "unsupported"
        };
        println!("native\t{status}\t{name}\t{}", native.arity);
    }
}

const MAIN_SLOT_LIMIT: usize = 1024;
const MAIN_INSTRUCTION_LIMIT: usize = 2048;
const OUTPUT_LIMIT: usize = 1024 * 1024;

fn slot(addr: Addr) -> Option<usize> {
    (addr.0 == 0)
        .then(|| usize::try_from(addr.1).ok())
        .flatten()
}

#[derive(Default)]
struct ExecutionStats {
    functions: usize,
    calls: usize,
    guard_exits: usize,
    compile_time: std::time::Duration,
    executable_bytes: Option<usize>,
    collections: usize,
    reclaimed: usize,
}

#[derive(Clone, Copy)]
enum FallbackSite {
    Handlers,
    Native(usize),
    Decimal(usize),
    InvalidSharedGet(usize),
    Driver(usize),
    DriverBudget,
    Frame,
    JitOrAotCall { pc: usize, function: usize },
}

impl FallbackSite {
    fn report(self, program: &Program) {
        use FallbackSite::*;
        let detail = match self {
            Handlers => "program has exception handlers".to_owned(),
            Native(name) => format!("unsupported native declaration {:?}", program.strings[name]),
            Decimal(index) => format!("invalid decimal at constant index {index}"),
            InvalidSharedGet(pc) => format!("invalid sharedget at bytecode PC {pc}"),
            DriverBudget => "driver instruction budget exhausted".to_owned(),
            Frame => "unsupported entry frame".to_owned(),
            Driver(pc) => format!(
                "driver stopped at bytecode PC {pc}: {:?}",
                program.code.get(pc)
            ),
            JitOrAotCall { pc, function } => {
                let name = program
                    .functions
                    .get(function)
                    .and_then(|decl| decl.name)
                    .and_then(|name| program.strings.get(name))
                    .map_or("<unnamed>", String::as_str);
                format!(
                    "function {function} ({name}) could not run locally, called at bytecode PC {pc}"
                )
            }
        };
        eprintln!("LLVM profile: {detail}");
    }
}

fn program_blocker(program: &Program) -> Option<FallbackSite> {
    if !program.handlers.is_empty() {
        return Some(FallbackSite::Handlers);
    }
    for native in &program.natives {
        if native.arity != 1
            || !matches!(
                program.strings[native.name].as_str(),
                "io.write" | "io.print"
            )
        {
            return Some(FallbackSite::Native(native.name));
        }
    }
    for (index, constant) in program.constants.iter().enumerate() {
        if let Const::Dec(text) = constant
            && mah_vm::decimal::Decimal::parse(&program.strings[*text]).is_none()
        {
            return Some(FallbackSite::Decimal(index));
        }
    }
    for (pc, instruction) in program.code.iter().enumerate() {
        if matches!(instruction, RawInstr::SharedGet { mode, .. } if *mode > 1) {
            return Some(FallbackSite::InvalidSharedGet(pc));
        }
    }
    None
}

fn run(
    program: &Program,
    bytecode: &[u8],
    baseline: Option<usize>,
    fallback_site: &mut FallbackSite,
) -> Option<(String, ExecutionStats)> {
    if let Some(blocker) = program_blocker(program) {
        *fallback_site = blocker;
        return None;
    }

    let main = program.functions.first()?;
    let count = usize::try_from(main.slot_count).ok()?;
    if count > MAIN_SLOT_LIMIT {
        return None;
    }
    let mut frame = vec![ScalarValue::Small(Scalar::NONE); count];
    let mut pc = usize::try_from(main.entry).ok()?;
    let mut retval = ScalarValue::Small(Scalar::NONE);
    let mut heap = Heap::default();
    let mut output = String::new();
    let mut backend = None;

    for _ in 0..MAIN_INSTRUCTION_LIMIT {
        *fallback_site = FallbackSite::Driver(pc);
        match program.code.get(pc)? {
            RawInstr::Halt => {
                let mut stats =
                    backend
                        .as_ref()
                        .map_or_else(ExecutionStats::default, |b: &Backend| ExecutionStats {
                            functions: b.compiled_count(),
                            calls: b.native_calls,
                            guard_exits: b.guard_exits,
                            compile_time: b.compile_time,
                            collections: 0,
                            reclaimed: 0,
                            executable_bytes: baseline.and_then(|before| {
                                anonymous_executable_bytes()
                                    .map(|after| after.saturating_sub(before))
                            }),
                        });
                stats.collections = heap.collections;
                stats.reclaimed = heap.reclaimed;
                return Some((output, stats));
            }
            RawInstr::Loadk { k, dest } => {
                let constant = program.constants.get(*k)?;
                *frame.get_mut(slot(*dest)?)? = match constant {
                    Const::Str(s) => ScalarValue::Small(heap.allocate_string(
                        program.strings.get(*s)?,
                        scalar_roots(&frame, Some(&retval)),
                    )?),
                    _ => ScalarValue::from_const(constant, &program.strings)?,
                };
            }
            RawInstr::Move { src, dest } => {
                *frame.get_mut(slot(*dest)?)? = frame.get(slot(*src)?)?.clone()
            }
            RawInstr::Not { a, dest } => {
                let value = !frame.get(slot(*a)?)?.truthy(&heap)?;
                *frame.get_mut(slot(*dest)?)? = ScalarValue::boolean(value);
            }
            RawInstr::Neg { a, dest } => {
                let value = frame.get(slot(*a)?)?.number()?.neg().ok()?;
                *frame.get_mut(slot(*dest)?)? = ScalarValue::from_number(value);
            }
            RawInstr::BinOp { op, a, b, dest } => {
                let (left, right) = (frame.get(slot(*a)?)?.clone(), frame.get(slot(*b)?)?.clone());
                let roots = scalar_roots(&frame, Some(&retval)).collect::<Vec<_>>();
                let value = Binary::decode(op)?.evaluate(&left, &right, &mut heap, &roots)?;
                *frame.get_mut(slot(*dest)?)? = value;
            }
            RawInstr::CallMethod {
                recv,
                name,
                args,
                trait_,
            } => {
                let method = program.strings.get(*name)?;
                let recv_value = frame.get(slot(*recv)?)?.small()?;
                let trait_name = trait_.and_then(|index| program.strings.get(index));
                match (
                    trait_name.map(String::as_str),
                    method.as_str(),
                    args.as_slice(),
                ) {
                    (None, "len", []) => {
                        let len = heap.collection_len(recv_value)?;
                        retval = ScalarValue::from_number(mah_vm::decimal::Decimal::from_i64(
                            i64::try_from(len).ok()?,
                        ));
                    }
                    (None, "push", [value]) => {
                        let value = frame.get(slot(*value)?)?.clone();
                        heap.vector_push(recv_value, value)?;
                        retval = ScalarValue::Small(Scalar::NONE);
                    }
                    (None, "push_start", [value]) => {
                        let value = frame.get(slot(*value)?)?.clone();
                        heap.vector_push_start(recv_value, value)?;
                        retval = ScalarValue::Small(Scalar::NONE);
                    }
                    (None, "pop", []) => {
                        retval = heap.vector_pop(recv_value, false)?;
                    }
                    (None, "pop_start", []) => {
                        retval = heap.vector_pop(recv_value, true)?;
                    }
                    (None, "copy", []) => {
                        retval = ScalarValue::Small(
                            heap.collection_copy(recv_value, scalar_roots(&frame, Some(&retval)))?,
                        );
                    }
                    (None, "copy", [deep]) => {
                        let deep = frame.get(slot(*deep)?)?;
                        if deep.truthy(&heap)? {
                            return None;
                        }
                        retval = ScalarValue::Small(
                            heap.collection_copy(recv_value, scalar_roots(&frame, Some(&retval)))?,
                        );
                    }
                    (None, "has", [key]) => {
                        let key = frame.get(slot(*key)?)?.clone();
                        retval = ScalarValue::boolean(heap.map_has(recv_value, &key)?);
                    }
                    (None, "remove", [key]) => {
                        let key = frame.get(slot(*key)?)?.clone();
                        retval = heap.map_remove(recv_value, &key)?;
                    }
                    (None, "keys", []) => {
                        retval = ScalarValue::Small(
                            heap.map_keys(recv_value, scalar_roots(&frame, Some(&retval)))?,
                        );
                    }
                    (None, "values", []) => {
                        retval = ScalarValue::Small(
                            heap.map_values(recv_value, scalar_roots(&frame, Some(&retval)))?,
                        );
                    }
                    (None, "join", []) => {
                        retval = heap.vector_join(
                            recv_value,
                            None,
                            scalar_roots(&frame, Some(&retval)),
                        )?;
                    }
                    (None, "join", [separator]) => {
                        let separator = frame.get(slot(*separator)?)?.clone();
                        retval = heap.vector_join(
                            recv_value,
                            Some(&separator),
                            scalar_roots(&frame, Some(&retval)),
                        )?;
                    }
                    (None, method, args) => {
                        if let Some(operation) = StringMethod::decode(method) {
                            let recv = heap.string_object(recv_value)?;
                            let arg = match (operation, args) {
                                (StringMethod::Len, []) => None,
                                (StringMethod::Len, _) => return None,
                                (_, [arg]) => Some(heap.string(frame.get(slot(*arg)?)?.small()?)?),
                                _ => return None,
                            };
                            retval = operation.evaluate(recv, arg)?;
                        } else {
                            let args = args
                                .iter()
                                .map(|addr| frame.get(slot(*addr)?).cloned())
                                .collect::<Option<Vec<_>>>()?;
                            retval = heap.string_method(
                                program,
                                recv_value,
                                method,
                                &args,
                                scalar_roots(&frame, Some(&retval)),
                            )?;
                        }
                    }
                    (Some("Index"), "index", [key]) => {
                        let key = frame.get(slot(*key)?)?.clone();
                        retval =
                            heap.index(recv_value, &key, scalar_roots(&frame, Some(&retval)))?;
                    }
                    (Some("IndexAssign"), "index_assign", [key, value]) => {
                        let key = frame.get(slot(*key)?)?.clone();
                        let value = frame.get(slot(*value)?)?.clone();
                        heap.index_assign(recv_value, key, value)?;
                        retval = ScalarValue::Small(Scalar::NONE);
                    }
                    _ => return None,
                }
            }
            RawInstr::Jmp { target } => {
                pc = *target;
                continue;
            }
            RawInstr::Jmpf { cond, target } => {
                if !frame.get(slot(*cond)?)?.truthy(&heap)? {
                    pc = *target;
                    continue;
                }
            }
            RawInstr::Closure { func, dest } => {
                *frame.get_mut(slot(*dest)?)? = ScalarValue::LocalFunction(*func)
            }
            RawInstr::Spread {
                target,
                source,
                keyword,
            } => {
                heap.spread(
                    frame.get(slot(*target)?)?.small()?,
                    frame.get(slot(*source)?)?.small()?,
                    *keyword,
                )?;
            }
            instruction @ (RawInstr::Call { .. }
            | RawInstr::CallKw { .. }
            | RawInstr::CallSpread { .. }) => {
                let (callee, args) = Arguments::read(program, instruction, &heap, |addr| {
                    frame.get(slot(addr)?).cloned()
                })?;
                let ScalarValue::LocalFunction(func) = callee else {
                    return None;
                };
                *fallback_site = FallbackSite::JitOrAotCall { pc, function: func };
                if backend.is_none() {
                    backend = Some(Backend::new(program, bytecode)?);
                }
                let backend = backend.as_mut()?;
                retval = heap.with_roots(scalar_roots(&frame, Some(&retval)), |heap| {
                    backend.call_values(program, func, args, heap)
                })?;
            }
            RawInstr::Retval { dest } => *frame.get_mut(slot(*dest)?)? = retval.clone(),
            RawInstr::Struct {
                type_idx,
                values,
                dest,
            } => {
                let fields = values
                    .iter()
                    .map(|addr| frame.get(slot(*addr)?)?.small())
                    .collect::<Option<Vec<_>>>()?;
                let handle = heap.allocate_struct(
                    program,
                    *type_idx,
                    fields,
                    scalar_roots(&frame, Some(&retval)),
                )?;
                *frame.get_mut(slot(*dest)?)? = ScalarValue::Small(handle);
            }
            RawInstr::Enum {
                type_idx,
                variant,
                values,
                dest,
            } => {
                let fields = values
                    .iter()
                    .map(|addr| frame.get(slot(*addr)?)?.small())
                    .collect::<Option<Vec<_>>>()?;
                let value = heap.allocate_enum(
                    program,
                    *type_idx,
                    *variant,
                    fields,
                    scalar_roots(&frame, Some(&retval)),
                )?;
                *frame.get_mut(slot(*dest)?)? = ScalarValue::Small(value);
            }
            RawInstr::GetField { obj, field, dest } => {
                let value = heap.get_field(program, frame.get(slot(*obj)?)?.small()?, *field)?;
                *frame.get_mut(slot(*dest)?)? = ScalarValue::Small(value);
            }
            RawInstr::SetField { obj, field, src } => {
                heap.set_field(
                    program,
                    frame.get(slot(*obj)?)?.small()?,
                    *field,
                    frame.get(slot(*src)?)?.small()?,
                )?;
            }
            RawInstr::MatchStruct {
                value,
                type_idx,
                dest,
            } => {
                let matched =
                    heap.matches_struct(program, frame.get(slot(*value)?)?.small()?, *type_idx)?;
                *frame.get_mut(slot(*dest)?)? = ScalarValue::boolean(matched);
            }
            RawInstr::MatchEnum {
                value,
                type_idx,
                variant,
                dest,
            } => {
                let matched = heap.matches_enum(
                    program,
                    frame.get(slot(*value)?)?.small()?,
                    *type_idx,
                    *variant,
                )?;
                *frame.get_mut(slot(*dest)?)? = ScalarValue::boolean(matched);
            }
            RawInstr::MatchRange {
                value,
                lo,
                hi,
                inclusive,
                dest,
            } => {
                let value = frame.get(slot(*value)?)?;
                let lo = match lo {
                    Some(addr) => Some(frame.get(slot(*addr)?)?),
                    None => None,
                };
                let hi = match hi {
                    Some(addr) => Some(frame.get(slot(*addr)?)?),
                    None => None,
                };
                let matched = matches_range(value, lo, hi, *inclusive, &heap);
                *frame.get_mut(slot(*dest)?)? = ScalarValue::boolean(matched);
            }
            RawInstr::MatchType {
                value,
                type_idx,
                dest,
            } => {
                let matched =
                    heap.matches_type(program, frame.get(slot(*value)?)?.small()?, *type_idx)?;
                *frame.get_mut(slot(*dest)?)? = ScalarValue::boolean(matched);
            }
            RawInstr::Vector { items, dest } => {
                let items = items
                    .iter()
                    .map(|addr| frame.get(slot(*addr)?).cloned())
                    .collect::<Option<Vec<_>>>()?;
                let value = heap.allocate_vector(items, scalar_roots(&frame, Some(&retval)))?;
                *frame.get_mut(slot(*dest)?)? = ScalarValue::Small(value);
            }
            RawInstr::Map { pairs, dest } => {
                if pairs.len() % 2 != 0 {
                    return None;
                }
                let values = pairs
                    .iter()
                    .map(|addr| frame.get(slot(*addr)?).cloned())
                    .collect::<Option<Vec<_>>>()?;
                let pairs = values
                    .chunks_exact(2)
                    .map(|pair| (pair[0].clone(), pair[1].clone()))
                    .collect();
                let value = heap.allocate_map(pairs, scalar_roots(&frame, Some(&retval)))?;
                *frame.get_mut(slot(*dest)?)? = ScalarValue::Small(value);
            }
            RawInstr::Native { native, args, dest } => {
                let [value] = args.as_slice() else {
                    return None;
                };
                frame.get(slot(*value)?)?.write(&heap, &mut output)?;
                if program.strings[program.natives.get(*native)?.name] == "io.print" {
                    output.push('\n');
                }
                if let Some(dest) = dest {
                    *frame.get_mut(slot(*dest)?)? = ScalarValue::Small(Scalar::NONE);
                }
                if output.len() > OUTPUT_LIMIT {
                    return None;
                }
            }
            _ => return None,
        }
        pc += 1;
    }
    *fallback_site = FallbackSite::DriverBudget;
    None
}

// A process-level proxy for JIT code pages. File-backed code (including
// the AOT image) and ORC bookkeeping allocations are excluded.
fn anonymous_executable_bytes() -> Option<usize> {
    let maps = std::fs::read_to_string("/proc/self/maps").ok()?;
    Some(
        maps.lines()
            .filter_map(|line| {
                let mut fields = line.split_whitespace();
                let (start, end) = fields.next()?.split_once('-')?;
                let access = fields.next()?;
                let _offset = fields.next()?;
                let device = fields.next()?;
                let _inode = fields.next()?;
                if device != "00:00"
                    || access.as_bytes().get(2) != Some(&b'x')
                    || fields.next().is_some()
                {
                    return None;
                }
                let start = usize::from_str_radix(start, 16).ok()?;
                let end = usize::from_str_radix(end, 16).ok()?;
                end.checked_sub(start)
            })
            .sum(),
    )
}

fn run_file(path: &str, args: &[String], stats: bool, profile: bool) -> ExitCode {
    let Ok(data) = std::fs::read(path) else {
        eprintln!("Error: file not found '{path}'");
        return ExitCode::from(2);
    };
    let bytecode = match bundle::split(&data) {
        Ok(Some((_info, bytes))) => bytes,
        Ok(None) => &data,
        Err(message) => {
            eprintln!("error: invalid .mahc file: {message}");
            return ExitCode::from(2);
        }
    };
    let program = match decode::decode(bytecode) {
        Ok(program) => program,
        Err(error) => {
            eprintln!("error: invalid .mahc file: {}", error.0);
            return ExitCode::from(2);
        }
    };
    let baseline = profile.then(anonymous_executable_bytes).flatten();
    let mut fallback_site = FallbackSite::Frame;
    if let Some((output, execution)) = run(&program, bytecode, baseline, &mut fallback_site) {
        let ExecutionStats {
            functions: compiled,
            calls,
            guard_exits: exits,
            compile_time,
            executable_bytes,
            collections,
            reclaimed,
        } = execution;
        if let Err(error) = io::stdout().lock().write_all(output.as_bytes()) {
            eprintln!("mah-llvm: {error}");
            return ExitCode::FAILURE;
        }
        if stats || profile {
            eprintln!(
                "LLVM {}: {compiled} function(s) compiled, {calls} native call(s)",
                if cfg!(feature = "jit") { "JIT" } else { "AOT" }
            );
            if exits != 0 {
                eprintln!("LLVM: {exits} guard exit(s) resumed locally");
            }
        }
        if profile {
            eprintln!("LLVM GC: {collections} collection(s), {reclaimed} object(s) reclaimed");
            eprintln!(
                "LLVM profile: compile_ns={} additional_anon_exec_bytes={}",
                compile_time.as_nanos(),
                executable_bytes.map_or_else(|| "unavailable".into(), |value| value.to_string())
            );
        }
        return ExitCode::SUCCESS;
    }

    // Only the in-memory output buffer may have changed. The reference
    // VM starts from the original artifact, with inherited I/O and args.
    if stats || profile {
        eprintln!(
            "LLVM {}: using interpreter fallback",
            if cfg!(feature = "jit") { "JIT" } else { "AOT" }
        );
    }
    if profile {
        fallback_site.report(&program);
    }
    fallback(
        ["run", path]
            .into_iter()
            .chain(args.iter().map(String::as_str)),
    )
}

fn coverage_file(path: &str) -> ExitCode {
    let Ok(data) = std::fs::read(path) else {
        eprintln!("Error: file not found '{path}'");
        return ExitCode::from(2);
    };
    let bytecode = match bundle::split(&data) {
        Ok(Some((_info, bytes))) => bytes,
        Ok(None) => &data,
        Err(message) => {
            eprintln!("error: invalid .mahc file: {message}");
            return ExitCode::from(2);
        }
    };
    match decode::decode(bytecode) {
        Ok(program) => {
            print_coverage(&program);
            ExitCode::SUCCESS
        }
        Err(error) => {
            eprintln!("error: invalid .mahc file: {}", error.0);
            ExitCode::from(2)
        }
    }
}

fn fallback(args: impl IntoIterator<Item = impl AsRef<OsStr>>) -> ExitCode {
    let interpreter = std::env::var_os("MAH_VM_FALLBACK").unwrap_or_else(|| "mah-vm".into());
    let error = Command::new(&interpreter).args(args).exec();
    eprintln!(
        "mah-llvm: could not start fallback {:?}: {error}",
        interpreter
    );
    ExitCode::from(2)
}

fn main() -> ExitCode {
    let args: Vec<_> = std::env::args().skip(1).collect();
    match args.as_slice() {
        #[cfg(feature = "jit")]
        [cmd, input, output] if cmd == "emit-object" || cmd == "emit-bundle-object" => {
            let result = (|| {
                let bytes = std::fs::read(input).ok()?;
                let program = decode::decode(&bytes).ok()?;
                let bundle = cmd == "emit-bundle-object";
                if bundle && program_blocker(&program).is_some() {
                    return Some(());
                }
                let (ir, functions) = native::emit_aot_ir(&program, &bytes);
                if bundle && functions == 0 {
                    return Some(());
                }
                orc::emit_object(&ir, &std::ffi::CString::new(output.as_str()).ok()?)
            })();
            if result.is_some() {
                ExitCode::SUCCESS
            } else {
                eprintln!("mah-llvm: could not compile {input} to an object file");
                ExitCode::from(2)
            }
        }

        [flag] if flag == "--version" => {
            println!(
                "mah-llvm {} (LLVM 23.1, x86_64-linux)",
                env!("CARGO_PKG_VERSION")
            );
            ExitCode::SUCCESS
        }
        [cmd, path] if cmd == "coverage" => coverage_file(path),
        [cmd, flag, path, rest @ ..] if cmd == "run" && flag == "--stats" => {
            run_file(path, rest, true, false)
        }
        [cmd, flag, path, rest @ ..] if cmd == "run" && flag == "--profile" => {
            run_file(path, rest, false, true)
        }
        [cmd, path, rest @ ..] if cmd == "run" => run_file(path, rest, false, false),
        [cmd, _, _] if cmd == "test" => fallback(args),
        _ => {
            eprintln!(
                "usage: mah-llvm --version | mah-llvm coverage <path> | mah-llvm run [--stats|--profile] <path> [args...] | mah-llvm test <path> <index>"
            );
            ExitCode::from(2)
        }
    }
}
