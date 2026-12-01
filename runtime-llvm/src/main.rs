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
mod value;

use std::ffi::OsStr;
use std::io::{self, Write};
use std::os::unix::process::CommandExt;
use std::process::{Command, ExitCode};

use mah_vm::decode::{Addr, Const, Program, RawInstr};
use mah_vm::{bundle, decode};

use native::Backend;
use value::{Scalar, ScalarValue};

const MAIN_SLOT_LIMIT: usize = 1024;
const MAIN_INSTRUCTION_LIMIT: usize = 2048;
const OUTPUT_LIMIT: usize = 1024 * 1024;

#[derive(Clone)]
enum Value<'p> {
    Scalar(ScalarValue),
    Str(std::borrow::Cow<'p, str>),
    Function(usize),
}

impl Value<'_> {
    fn scalar(&self) -> Option<Scalar> {
        match self {
            Self::Scalar(value) => value.small(),
            _ => None,
        }
    }

    fn truthy(&self) -> Option<bool> {
        match self {
            Self::Scalar(value) => value.truthy(None),
            Self::Str(value) => Some(!value.is_empty()),
            Self::Function(_) => Some(true),
        }
    }

    fn write(&self, output: &mut String) -> Option<()> {
        match self {
            Self::Scalar(value) => value.write(output)?,
            Self::Str(value) => output.push_str(value),
            Self::Function(_) => return None,
        }
        Some(())
    }
}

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
}

fn supports_program(program: &Program) -> bool {
    // Defer loader/runtime diagnostics and capabilities outside this
    // slice to the reference VM before any output is published.
    program.handlers.is_empty()
        && program.natives.iter().all(|r| {
            r.arity == 1 && matches!(program.strings[r.name].as_str(), "io.write" | "io.print")
        })
        && program.constants.iter().all(|c| match c {
            Const::Dec(index) => {
                mah_vm::decimal::Decimal::parse(&program.strings[*index]).is_some()
            }
            _ => true,
        })
        && !program
            .code
            .iter()
            .any(|i| matches!(i, RawInstr::SharedGet { mode, .. } if *mode > 1))
}

fn run(
    program: &Program,
    bytecode: &[u8],
    baseline: Option<usize>,
) -> Option<(String, ExecutionStats)> {
    if !supports_program(program) {
        return None;
    }

    let main = program.functions.first()?;
    let count = usize::try_from(main.slot_count).ok()?;
    if count > MAIN_SLOT_LIMIT {
        return None;
    }
    let mut frame = vec![Value::Scalar(ScalarValue::Small(Scalar::NONE)); count];
    let mut pc = usize::try_from(main.entry).ok()?;
    let mut retval = Value::Scalar(ScalarValue::Small(Scalar::NONE));
    let mut output = String::new();
    let mut backend = None;

    for _ in 0..MAIN_INSTRUCTION_LIMIT {
        match program.code.get(pc)? {
            RawInstr::Halt => {
                let stats = backend
                    .as_ref()
                    .map_or_else(ExecutionStats::default, |b: &Backend| ExecutionStats {
                        functions: b.compiled_count(),
                        calls: b.native_calls,
                        guard_exits: b.guard_exits,
                        compile_time: b.compile_time,
                        executable_bytes: baseline.and_then(|before| {
                            anonymous_executable_bytes().map(|after| after.saturating_sub(before))
                        }),
                    });
                return Some((output, stats));
            }
            RawInstr::Loadk { k, dest } => {
                let constant = program.constants.get(*k)?;
                *frame.get_mut(slot(*dest)?)? = match constant {
                    Const::Str(s) => Value::Str(program.strings.get(*s)?.as_str().into()),
                    _ => Value::Scalar(ScalarValue::Small(Scalar::from_const(
                        constant,
                        &program.strings,
                    )?)),
                };
            }
            RawInstr::Move { src, dest } => {
                *frame.get_mut(slot(*dest)?)? = frame.get(slot(*src)?)?.clone()
            }
            RawInstr::Not { a, dest } => {
                let value = !frame.get(slot(*a)?)?.truthy()?;
                *frame.get_mut(slot(*dest)?)? = Value::Scalar(ScalarValue::boolean(value));
            }
            RawInstr::Jmp { target } if *target > pc => {
                pc = *target;
                continue;
            }
            RawInstr::Jmpf { cond, target } if *target > pc => {
                if !frame.get(slot(*cond)?)?.truthy()? {
                    pc = *target;
                    continue;
                }
            }
            RawInstr::Closure { func, dest } => {
                *frame.get_mut(slot(*dest)?)? = Value::Function(*func)
            }
            RawInstr::Call { callee, args } => {
                let Value::Function(func) = *frame.get(slot(*callee)?)? else {
                    return None;
                };
                let mut heap = abi::Heap::default();
                let args = args
                    .iter()
                    .map(|addr| match frame.get(slot(*addr)?)? {
                        Value::Str(string) => heap.allocate_string(string),
                        value => value.scalar(),
                    })
                    .collect::<Option<Vec<_>>>()?;
                if backend.is_none() {
                    backend = Some(Backend::new(program, bytecode)?);
                }
                let result = backend.as_mut()?.call(program, func, args, &mut heap)?;
                retval = match result
                    .small()
                    .filter(|value| value.tag == Scalar::HANDLE_TAG)
                {
                    Some(handle) => Value::Str(heap.string(handle)?.to_owned().into()),
                    None => Value::Scalar(result),
                };
            }
            RawInstr::Retval { dest } => *frame.get_mut(slot(*dest)?)? = retval.clone(),
            RawInstr::Native { native, args, dest } => {
                let [value] = args.as_slice() else {
                    return None;
                };
                frame.get(slot(*value)?)?.write(&mut output)?;
                if program.strings[program.natives.get(*native)?.name] == "io.print" {
                    output.push('\n');
                }
                if let Some(dest) = dest {
                    *frame.get_mut(slot(*dest)?)? = Value::Scalar(ScalarValue::Small(Scalar::NONE));
                }
                if output.len() > OUTPUT_LIMIT {
                    return None;
                }
            }
            _ => return None,
        }
        pc += 1;
    }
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
    if let Some((output, execution)) = run(&program, bytecode, baseline) {
        let ExecutionStats {
            functions: compiled,
            calls,
            guard_exits: exits,
            compile_time,
            executable_bytes,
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
    fallback(
        ["run", path]
            .into_iter()
            .chain(args.iter().map(String::as_str)),
    )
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
                if bundle && !supports_program(&program) {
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
                "usage: mah-llvm --version | mah-llvm run [--stats|--profile] <path> [args...] | mah-llvm test <path> <index>"
            );
            ExitCode::from(2)
        }
    }
}
