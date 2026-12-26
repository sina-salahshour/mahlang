//! `Program` (raw indices, `crate::decode`) -> `LinkedProgram` (resolved
//! strings/constants/types/functions/natives) -- a Rust port of
//! `code_interpreter.py`'s `_link`. Every string used anywhere in the
//! program is interned exactly once into an `Rc<str>`, so every later
//! lookup (a `getfield`'s field name, a method name, a type name) is a
//! cheap refcount bump, never a fresh allocation -- see the spec's
//! performance section.

use std::rc::Rc;

use crate::decimal::Decimal;
use crate::decode::{
    self, Addr, BinOp, Const, FunctionDecl, HandlerEntry, Meta, NativeRef, Program, RawInstr, TypeBody, TypeDecl,
    RUNTIME_ERROR_VARIANTS,
};

use super::value::{FunctionInfo, TypeData, Value, PRIMITIVE_TYPE_NAMES};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum NativeFn {
    IoPrint,
    IoWrite,
    IoPrintFlush,
    IoStreamWrite,
    IoStreamFlush,
    IoStreamSetBuffering,
    IoStreamGetBuffering,
    IoStreamIsTerminal,
    IoStreamDiscard,
    IoStreamReadLine,
    IoStreamReadAll,
    IoStreamReadBytes,
    IoStreamEnterRaw,
    IoStreamLeaveRaw,
    IoInput,
    MathSin,
    MathCos,
    TimeSleepAsync,
    /// M27 (1.5): `std:math`'s transcendental functions -- all computed in
    /// f64, like `math.sin`/`math.cos` (docs/MAHC_FORMAT.md #4.4).
    MathTan,
    MathAsin,
    MathAcos,
    MathAtan,
    MathAtan2,
    MathExp,
    MathLog,
    MathLog10,
    /// M30 (1.7): reflection and characters, for std:json/std:csv.
    ValueTypeName,
    ValueFields,
    ValueVariant,
    StringChars,
    StringCodePoint,
    StringFromCodePoint,
    /// M31 (1.8): the shared xoshiro256** generator, for std:random.
    RandomSeed,
    RandomFresh,
    RandomNext,
    RandomBelow,
    /// M32 (1.9): std:regex's matcher, over canonical patterns.
    RegexFind,
    RegexFindAll,
    /// M33 (1.10): the async `input`.
    IoReadLine,
    /// M34 (1.11): std:time and std:async.
    TimeNowMs,
    TimeMonotonicMs,
    TimeCancel,
    PromiseNew,
    PromiseResolve,
    PromiseFail,
    /// M35 (1.12): std:fs (runtime/src/vm/fs.rs).
    FsReadText,
    FsWriteText,
    FsAppendText,
    FsInfo,
    FsListDir,
    FsMkdir,
    FsRemove,
    FsRename,
    FsCopy,
    FsTempDir,
    FsOpen,
    FsReadLine,
    FsReadAll,
    FsWrite,
    FsClose,
    /// M36 (1.13): std:process (runtime/src/vm/process.rs).
    ProcessArgs,
    ProcessExit,
    ProcessEnvGet,
    ProcessEnvSet,
    ProcessEnvRemove,
    ProcessEnvAll,
    ProcessCwd,
    ProcessPid,
    ProcessPlatform,
    ProcessRun,
    /// M41a (1.14): std:reflect (runtime/src/vm/reflect.rs).
    ReflectTypeOf,
    ReflectSignature,
    ReflectSchema,
    ReflectMethods,
    ReflectImplements,
    ReflectConstruct,
    ReflectConstructVariant,
    /// M41b (1.15)
    ReflectDecorators,
    /// M41c (1.16): the hook machinery (runtime/src/vm/reflect.rs).
    HooksHas,
    HooksAdopt,
    HooksSameFn,
    HooksSetType,
    HooksSetParam,
    HooksOf,
    HooksGetField,
    HooksSetField,
    /// M37 (1.17): std:bytes (runtime/src/vm/bytes.rs) and binary std:fs.
    BytesNew,
    BytesFromVector,
    BytesFromHex,
    BytesFromBase64,
    FsReadBytes,
    FsWriteBytes,
    FsAppendBytes,
    FsFileReadBytes,
    FsFileWriteBytes,
    /// M38 (1.18): std:socket (runtime/src/vm/socket.rs).
    SocketConnect,
    SocketListen,
    SocketAccept,
    SocketSend,
    SocketRecv,
    SocketShutdown,
    SocketClose,
    /// M39 (1.19): TLS on an open socket (std:http).
    SocketStartTls,
    /// M42 (1.20): TLS servers.
    SocketTlsServerConfig,
    SocketStartTlsServer,
    /// M44 (1.21): std:thread (runtime/src/vm/thread.rs).
    ThreadSpawn,
    ThreadSubmit,
    ThreadClose,
    ThreadJoin,
    ThreadPending,
    ThreadCurrent,
    ThreadCores,
    RefNew,
    RefGet,
    RefSet,
    SemaphoreNew,
    SemaphoreAcquire,
    SemaphoreTryAcquire,
    SemaphoreRelease,
    SemaphoreAvailable,
    ChannelNew,
    ChannelSend,
    ChannelRecv,
    ChannelTryRecv,
    ChannelClose,
    ChannelLen,
    ChannelClosed,
}

/// Whether this VM implements a native of that name (any arity) -- for
/// `decode.rs`'s message about a file newer than this VM.
pub fn is_known_native(name: &str) -> bool {
    native_by_name(name).is_some()
}

pub(super) fn native_by_name(name: &str) -> Option<(u64, NativeFn)> {
    let (arity, _) = crate::contract::native_signature(name)?;
    let native = match name {
        "io.print" => NativeFn::IoPrint,
        "io.write" => NativeFn::IoWrite,
        "io.print_flush" => NativeFn::IoPrintFlush,
        "io.stream_write" => NativeFn::IoStreamWrite,
        "io.stream_flush" => NativeFn::IoStreamFlush,
        "io.stream_set_buffering" => NativeFn::IoStreamSetBuffering,
        "io.stream_get_buffering" => NativeFn::IoStreamGetBuffering,
        "io.stream_is_terminal" => NativeFn::IoStreamIsTerminal,
        "io.stream_discard" => NativeFn::IoStreamDiscard,
        "io.stream_read_line" => NativeFn::IoStreamReadLine,
        "io.stream_read_all" => NativeFn::IoStreamReadAll,
        "io.stream_read_bytes" => NativeFn::IoStreamReadBytes,
        "io.stream_enter_raw" => NativeFn::IoStreamEnterRaw,
        "io.stream_leave_raw" => NativeFn::IoStreamLeaveRaw,
        "io.input" => NativeFn::IoInput,
        "math.sin" => NativeFn::MathSin,
        "math.cos" => NativeFn::MathCos,
        "time.sleep_async" => NativeFn::TimeSleepAsync,
        "math.tan" => NativeFn::MathTan,
        "math.asin" => NativeFn::MathAsin,
        "math.acos" => NativeFn::MathAcos,
        "math.atan" => NativeFn::MathAtan,
        "math.atan2" => NativeFn::MathAtan2,
        "math.exp" => NativeFn::MathExp,
        "math.log" => NativeFn::MathLog,
        "math.log10" => NativeFn::MathLog10,
        "value.type_name" => NativeFn::ValueTypeName,
        "value.fields" => NativeFn::ValueFields,
        "value.variant" => NativeFn::ValueVariant,
        "string.chars" => NativeFn::StringChars,
        "string.code_point" => NativeFn::StringCodePoint,
        "string.from_code_point" => NativeFn::StringFromCodePoint,
        "random.seed" => NativeFn::RandomSeed,
        "random.fresh" => NativeFn::RandomFresh,
        "random.next" => NativeFn::RandomNext,
        "random.below" => NativeFn::RandomBelow,
        "regex.find" => NativeFn::RegexFind,
        "regex.find_all" => NativeFn::RegexFindAll,
        "io.read_line" => NativeFn::IoReadLine,
        "time.now_ms" => NativeFn::TimeNowMs,
        "time.monotonic_ms" => NativeFn::TimeMonotonicMs,
        "time.cancel" => NativeFn::TimeCancel,
        "promise.new" => NativeFn::PromiseNew,
        "promise.resolve" => NativeFn::PromiseResolve,
        "promise.fail" => NativeFn::PromiseFail,
        "fs.read_text" => NativeFn::FsReadText,
        "fs.write_text" => NativeFn::FsWriteText,
        "fs.append_text" => NativeFn::FsAppendText,
        "fs.info" => NativeFn::FsInfo,
        "fs.list_dir" => NativeFn::FsListDir,
        "fs.mkdir" => NativeFn::FsMkdir,
        "fs.remove" => NativeFn::FsRemove,
        "fs.rename" => NativeFn::FsRename,
        "fs.copy" => NativeFn::FsCopy,
        "fs.temp_dir" => NativeFn::FsTempDir,
        "fs.open" => NativeFn::FsOpen,
        "fs.read_line" => NativeFn::FsReadLine,
        "fs.read_all" => NativeFn::FsReadAll,
        "fs.write" => NativeFn::FsWrite,
        "fs.close" => NativeFn::FsClose,
        "process.args" => NativeFn::ProcessArgs,
        "process.exit" => NativeFn::ProcessExit,
        "process.env_get" => NativeFn::ProcessEnvGet,
        "process.env_set" => NativeFn::ProcessEnvSet,
        "process.env_remove" => NativeFn::ProcessEnvRemove,
        "process.env_all" => NativeFn::ProcessEnvAll,
        "process.cwd" => NativeFn::ProcessCwd,
        "process.pid" => NativeFn::ProcessPid,
        "process.platform" => NativeFn::ProcessPlatform,
        "process.run" => NativeFn::ProcessRun,
        "reflect.type_of" => NativeFn::ReflectTypeOf,
        "reflect.signature" => NativeFn::ReflectSignature,
        "reflect.schema" => NativeFn::ReflectSchema,
        "reflect.methods" => NativeFn::ReflectMethods,
        "reflect.implements" => NativeFn::ReflectImplements,
        "reflect.construct" => NativeFn::ReflectConstruct,
        "reflect.construct_variant" => NativeFn::ReflectConstructVariant,
        "reflect.decorators" => NativeFn::ReflectDecorators,
        "hooks.has" => NativeFn::HooksHas,
        "hooks.adopt" => NativeFn::HooksAdopt,
        "hooks.same_fn" => NativeFn::HooksSameFn,
        "hooks.set_type" => NativeFn::HooksSetType,
        "hooks.set_param" => NativeFn::HooksSetParam,
        "hooks.of" => NativeFn::HooksOf,
        "hooks.get_field" => NativeFn::HooksGetField,
        "hooks.set_field" => NativeFn::HooksSetField,
        "bytes.new" => NativeFn::BytesNew,
        "bytes.from_vector" => NativeFn::BytesFromVector,
        "bytes.from_hex" => NativeFn::BytesFromHex,
        "bytes.from_base64" => NativeFn::BytesFromBase64,
        "fs.read_bytes" => NativeFn::FsReadBytes,
        "fs.write_bytes" => NativeFn::FsWriteBytes,
        "fs.append_bytes" => NativeFn::FsAppendBytes,
        "fs.file_read_bytes" => NativeFn::FsFileReadBytes,
        "fs.file_write_bytes" => NativeFn::FsFileWriteBytes,
        "socket.connect" => NativeFn::SocketConnect,
        "socket.listen" => NativeFn::SocketListen,
        "socket.accept" => NativeFn::SocketAccept,
        "socket.send" => NativeFn::SocketSend,
        "socket.recv" => NativeFn::SocketRecv,
        "socket.shutdown" => NativeFn::SocketShutdown,
        "socket.close" => NativeFn::SocketClose,
        "socket.start_tls" => NativeFn::SocketStartTls,
        "socket.tls_server_config" => NativeFn::SocketTlsServerConfig,
        "socket.start_tls_server" => NativeFn::SocketStartTlsServer,
        "thread.spawn" => NativeFn::ThreadSpawn,
        "thread.submit" => NativeFn::ThreadSubmit,
        "thread.close" => NativeFn::ThreadClose,
        "thread.join" => NativeFn::ThreadJoin,
        "thread.pending" => NativeFn::ThreadPending,
        "thread.current" => NativeFn::ThreadCurrent,
        "thread.cores" => NativeFn::ThreadCores,
        "thread.ref_new" => NativeFn::RefNew,
        "thread.ref_get" => NativeFn::RefGet,
        "thread.ref_set" => NativeFn::RefSet,
        "thread.semaphore_new" => NativeFn::SemaphoreNew,
        "thread.semaphore_acquire" => NativeFn::SemaphoreAcquire,
        "thread.semaphore_try_acquire" => NativeFn::SemaphoreTryAcquire,
        "thread.semaphore_release" => NativeFn::SemaphoreRelease,
        "thread.semaphore_available" => NativeFn::SemaphoreAvailable,
        "thread.channel_new" => NativeFn::ChannelNew,
        "thread.channel_send" => NativeFn::ChannelSend,
        "thread.channel_recv" => NativeFn::ChannelRecv,
        "thread.channel_try_recv" => NativeFn::ChannelTryRecv,
        "thread.channel_close" => NativeFn::ChannelClose,
        "thread.channel_len" => NativeFn::ChannelLen,
        "thread.channel_closed" => NativeFn::ChannelClosed,
        _ => return None,
    };
    Some((arity, native))
}

pub enum TypeKind {
    Struct(Vec<Rc<str>>),
    /// `(variant name, field names)`, declaration order.
    Enum(Vec<(Rc<str>, Vec<Rc<str>>)>),
}

pub struct TypeInfo {
    pub name: Rc<str>,
    pub kind: TypeKind,
}

impl TypeInfo {
    pub fn field_names(&self) -> Option<&[Rc<str>]> {
        match &self.kind {
            TypeKind::Struct(f) => Some(f),
            TypeKind::Enum(_) => None,
        }
    }
    pub fn variants(&self) -> Option<&[(Rc<str>, Vec<Rc<str>>)]> {
        match &self.kind {
            TypeKind::Enum(v) => Some(v),
            TypeKind::Struct(_) => None,
        }
    }
}

pub struct DebugIndex {
    /// Ascending pcs, parallel to `runs`.
    pub pcs: Vec<usize>,
    pub runs: Vec<(usize, u64, u64)>, // (file_idx, line, col)
    pub file_paths: Vec<Rc<str>>,
}

pub enum LinkedInstr {
    Halt,
    Move { src: Addr, dest: Addr },
    Loadk { value: Value, dest: Addr },
    Jmp { target: usize },
    Jmpf { cond: Addr, target: usize },
    Jmpset { param: Addr, target: usize },
    BinOp { op: BinOp, a: Addr, b: Addr, dest: Addr },
    CompareBranch { op: BinOp, a: Addr, b: Addr, dest: Addr, target: usize },
    Neg { a: Addr, dest: Addr },
    Not { a: Addr, dest: Addr },
    Closure { func: Rc<FunctionInfo>, dest: Addr },
    Call { callee: Addr, args: Vec<Addr> },
    CallKw { callee: Addr, args: Vec<Addr>, kwnames: Vec<Rc<str>> },
    Ret { value: Addr },
    Retval { dest: Addr },
    CallMethod { recv: Addr, name: Rc<str>, args: Vec<Addr>, trait_: Option<Rc<str>> },
    CallMethodKw { recv: Addr, name: Rc<str>, args: Vec<Addr>, kwnames: Vec<Rc<str>>, trait_: Option<Rc<str>> },
    CallSpread { callee: Addr, args: Addr, kwargs: Addr },
    CallMethodSpread { recv: Addr, name: Rc<str>, args: Addr, kwargs: Addr, trait_: Option<Rc<str>> },
    Spread { target: Addr, source: Addr, keyword: bool },
    LoadType { value: Value, dest: Addr },
    /// M41b (1.15): `kind` 0 function `a`, 1 parameter `b` of function `a`,
    /// 2 type `a`, 3 field `b` of struct `a`, 4 variant `b` of enum `a`
    Decorate { kind: u64, a: usize, b: usize, values: Vec<Addr> },
    /// M41c (1.16): `dest` <- the WrapParam hooks of parameter `param` of function `func`, or `none`
    ParamHooks { func: usize, param: usize, dest: Addr },
    Defmethod { closure: Addr, type_name: Rc<str>, trait_: Option<Rc<str>>, name: Rc<str>, is_method: bool },
    Detach { callee: Addr, args: Vec<Addr>, dest: Addr },
    DetachKw { callee: Addr, args: Vec<Addr>, kwnames: Vec<Rc<str>>, dest: Addr },
    DetachMethod { recv: Addr, name: Rc<str>, args: Vec<Addr>, trait_: Option<Rc<str>>, dest: Addr },
    DetachMethodKw {
        recv: Addr,
        name: Rc<str>,
        args: Vec<Addr>,
        kwnames: Vec<Rc<str>>,
        trait_: Option<Rc<str>>,
        dest: Addr,
    },
    Await { promise: Addr, dest: Addr },
    Struct { type_idx: usize, values: Vec<Addr>, dest: Addr },
    Enum { type_idx: usize, variant: usize, values: Vec<Addr>, dest: Addr },
    GetField { obj: Addr, field: Rc<str>, dest: Addr },
    SetField { obj: Addr, field: Rc<str>, src: Addr },
    MatchStruct { value: Addr, type_idx: usize, dest: Addr },
    MatchEnum { value: Addr, type_idx: usize, variant: usize, dest: Addr },
    MatchFail,
    MatchRange { value: Addr, lo: Option<Addr>, hi: Option<Addr>, inclusive: bool, dest: Addr },
    Vector { items: Vec<Addr>, dest: Addr },
    Map { pairs: Vec<Addr>, dest: Addr },
    DeferPush,
    DeferAdd { closure: Addr },
    DeferPeek { dest: Addr },
    DeferPop { dest: Addr },
    DeferScopePop,
    /// M25 (1.4)
    MatchType { value: Addr, type_idx: usize, dest: Addr },
    /// M25 (1.4)
    DeferDepth { dest: Addr },
    /// M25 (1.4)
    DeferAbove { depth: Addr, dest: Addr },
    /// M25 (1.4)
    Throw { value: Addr },
    /// M45: `atomic` is the native's name when a transaction may not call it
    /// (`thread::ATOMIC_REFUSED_NATIVES`, docs/_archive/contracts/M45_atomic.md #6.7).
    Native { native: NativeFn, args: Vec<Addr>, dest: Option<Addr>, atomic: Option<&'static str> },
    /// M44/M45 (1.21, docs/_archive/contracts/M45_atomic.md #6.3): shared variables
    /// (`name`, the source name, is for messages); `working` = mode 1
    /// (lexically inside `atomic`).
    SharedGet { index: u64, name: Rc<str>, working: bool, dest: Addr },
    SharedSet { index: u64, name: Rc<str>, src: Addr },
    AtomicBegin,
    AtomicEnd,
    AtomicAbort,
    Retry,
}

pub struct LinkedProgram {
    /// M41a: what `std:reflect` reads -- the constants, strings, META and the
    /// number of built-in types (user types follow them in `types`).
    pub constants: Vec<Value>,
    pub strings: Vec<Rc<str>>,
    pub meta: Option<Meta>,
    pub builtin_type_count: usize,
    pub types: Vec<TypeInfo>,
    pub functions: Vec<Rc<FunctionInfo>>,
    pub code: Vec<LinkedInstr>,
    pub debug: Option<DebugIndex>,
    /// M25 (docs/MAHC_FORMAT.md #4.8): copied straight through -- addresses
    /// are already final instruction indices, no relinking needed.
    pub handlers: Vec<HandlerEntry>,
}

fn convert_const(c: &Const, strings: &[String]) -> decode::FResult<Value> {
    Ok(match c {
        Const::None => Value::None,
        Const::False => Value::Bool(false),
        Const::True => Value::Bool(true),
        Const::Int(groups) => Value::Number(Decimal::from_zigzag_groups(groups)),
        Const::Dec(idx) => {
            let text = &strings[*idx];
            match Decimal::parse(text) {
                Some(d) => Value::Number(d),
                None => return Err(decode::FormatError(format!("invalid decimal constant '{text}'"))),
            }
        }
        Const::Str(idx) => Value::string(strings[*idx].as_str()),
    })
}

fn build_types(type_decls: &[TypeDecl], interned: &[Rc<str>], minor: u16) -> Vec<TypeInfo> {
    let promise_variants = if minor >= 4 {
        vec![
            (Rc::from("Pending"), vec![]),
            (Rc::from("Settled"), vec![Rc::from("value")]),
            (Rc::from("Failed"), vec![Rc::from("error")]),
        ]
    } else {
        vec![(Rc::from("Pending"), vec![]), (Rc::from("Settled"), vec![Rc::from("value")])]
    };
    let mut infos = vec![
        TypeInfo {
            name: Rc::from("Option"),
            kind: TypeKind::Enum(vec![(Rc::from("none"), vec![]), (Rc::from("some"), vec![Rc::from("value")])]),
        },
        TypeInfo { name: Rc::from("Promise"), kind: TypeKind::Enum(promise_variants) },
    ];
    if minor >= 4 {
        // M25 (docs/MAHC_FORMAT.md #4.1): the built-in `RuntimeError` enum,
        // index 2 -- every variant has one field, `message`.
        infos.push(TypeInfo {
            name: Rc::from("RuntimeError"),
            kind: TypeKind::Enum(
                RUNTIME_ERROR_VARIANTS.iter().map(|&v| (Rc::from(v), vec![Rc::from("message")])).collect(),
            ),
        });
    }
    for t in type_decls {
        let name = interned[t.name].clone();
        let kind = match &t.body {
            TypeBody::Struct(fields) => TypeKind::Struct(fields.iter().map(|&i| interned[i].clone()).collect()),
            TypeBody::Enum(variants) => TypeKind::Enum(
                variants
                    .iter()
                    .map(|(vn, vf)| (interned[*vn].clone(), vf.iter().map(|&i| interned[i].clone()).collect()))
                    .collect(),
            ),
        };
        infos.push(TypeInfo { name, kind });
    }
    infos
}

fn validate_natives(
    native_refs: &[NativeRef],
    strings: &[String],
) -> decode::FResult<Vec<(NativeFn, Option<&'static str>)>> {
    let mut out = Vec::with_capacity(native_refs.len());
    for r in native_refs {
        let name = &strings[r.name];
        match native_by_name(name) {
            Some((arity, nf)) if arity == r.arity => {
                let atomic = super::thread::ATOMIC_REFUSED_NATIVES.iter().copied().find(|n| *n == name.as_str());
                out.push((nf, atomic));
            }
            _ => {
                return Err(decode::FormatError(format!(
                    "this VM does not support native '{name}' (arity {})",
                    r.arity
                )))
            }
        }
    }
    Ok(out)
}

fn build_functions(decls: &[FunctionDecl], interned: &[Rc<str>]) -> Vec<Rc<FunctionInfo>> {
    decls
        .iter()
        .enumerate()
        .map(|(index, fd)| {
            let name = fd.name.map(|i| interned[i].clone());
            let params = fd
                .params
                .as_ref()
                .map(|ps| ps.iter().map(|&(i, has_default)| (interned[i].clone(), has_default)).collect());
            Rc::new(FunctionInfo {
                index,
                entry: fd.entry as usize,
                slot_count: fd.slot_count as usize,
                param_count: fd.param_count as usize,
                name,
                params,
                keyword_slots: Default::default(),
                scalar_job: Default::default(),
                rest: fd.rest,
            })
        })
        .collect()
}

#[allow(clippy::too_many_arguments)]
fn link_instr(
    instr: &RawInstr,
    interned: &[Rc<str>],
    constants: &[Value],
    functions: &[Rc<FunctionInfo>],
    natives: &[(NativeFn, Option<&'static str>)],
    types: &[TypeInfo],
) -> LinkedInstr {
    let s = |i: usize| interned[i].clone();
    let s_opt = |i: Option<usize>| i.map(s);
    let s_list = |v: &[usize]| v.iter().map(|&i| s(i)).collect::<Vec<_>>();
    match instr {
        RawInstr::Halt => LinkedInstr::Halt,
        RawInstr::Move { src, dest } => LinkedInstr::Move { src: *src, dest: *dest },
        RawInstr::Loadk { k, dest } => LinkedInstr::Loadk { value: constants[*k].clone(), dest: *dest },
        RawInstr::Jmp { target } => LinkedInstr::Jmp { target: *target },
        RawInstr::Jmpf { cond, target } => LinkedInstr::Jmpf { cond: *cond, target: *target },
        RawInstr::Jmpset { param, target } => LinkedInstr::Jmpset { param: *param, target: *target },
        RawInstr::BinOp { op, a, b, dest } => LinkedInstr::BinOp { op: op.clone(), a: *a, b: *b, dest: *dest },
        RawInstr::Neg { a, dest } => LinkedInstr::Neg { a: *a, dest: *dest },
        RawInstr::Not { a, dest } => LinkedInstr::Not { a: *a, dest: *dest },
        RawInstr::Closure { func, dest } => LinkedInstr::Closure { func: functions[*func].clone(), dest: *dest },
        RawInstr::Call { callee, args } => LinkedInstr::Call { callee: *callee, args: args.clone() },
        RawInstr::CallKw { callee, args, kwnames } => {
            LinkedInstr::CallKw { callee: *callee, args: args.clone(), kwnames: s_list(kwnames) }
        }
        RawInstr::Ret { value } => LinkedInstr::Ret { value: *value },
        RawInstr::Retval { dest } => LinkedInstr::Retval { dest: *dest },
        RawInstr::CallMethod { recv, name, args, trait_ } => {
            LinkedInstr::CallMethod { recv: *recv, name: s(*name), args: args.clone(), trait_: s_opt(*trait_) }
        }
        RawInstr::CallMethodKw { recv, name, args, kwnames, trait_ } => LinkedInstr::CallMethodKw {
            recv: *recv,
            name: s(*name),
            args: args.clone(),
            kwnames: s_list(kwnames),
            trait_: s_opt(*trait_),
        },
        RawInstr::CallSpread { callee, args, kwargs } => {
            LinkedInstr::CallSpread { callee: *callee, args: *args, kwargs: *kwargs }
        }
        RawInstr::CallMethodSpread { recv, name, args, kwargs, trait_ } => LinkedInstr::CallMethodSpread {
            recv: *recv,
            name: s(*name),
            args: *args,
            kwargs: *kwargs,
            trait_: s_opt(*trait_),
        },
        RawInstr::Spread { target, source, keyword } => {
            LinkedInstr::Spread { target: *target, source: *source, keyword: *keyword }
        }
        RawInstr::LoadType { kind, index, dest } => {
            let name: Rc<str> = if *kind == 0 { types[*index].name.clone() } else { Rc::from(PRIMITIVE_TYPE_NAMES[*index]) };
            LinkedInstr::LoadType {
                value: Value::Type(Rc::new(TypeData { kind: *kind, index: *index, name })),
                dest: *dest,
            }
        }
        RawInstr::ParamHooks { func, param, dest } => {
            LinkedInstr::ParamHooks { func: *func, param: *param, dest: *dest }
        }
        RawInstr::Decorate { kind, a, b, values } => {
            LinkedInstr::Decorate { kind: *kind, a: *a, b: *b, values: values.clone() }
        }
        RawInstr::Defmethod { closure, type_name, trait_, name, is_method } => LinkedInstr::Defmethod {
            closure: *closure,
            type_name: s(*type_name),
            trait_: s_opt(*trait_),
            name: s(*name),
            is_method: *is_method,
        },
        RawInstr::Detach { callee, args, dest } => {
            LinkedInstr::Detach { callee: *callee, args: args.clone(), dest: *dest }
        }
        RawInstr::DetachKw { callee, args, kwnames, dest } => {
            LinkedInstr::DetachKw { callee: *callee, args: args.clone(), kwnames: s_list(kwnames), dest: *dest }
        }
        RawInstr::DetachMethod { recv, name, args, trait_, dest } => LinkedInstr::DetachMethod {
            recv: *recv,
            name: s(*name),
            args: args.clone(),
            trait_: s_opt(*trait_),
            dest: *dest,
        },
        RawInstr::DetachMethodKw { recv, name, args, kwnames, trait_, dest } => LinkedInstr::DetachMethodKw {
            recv: *recv,
            name: s(*name),
            args: args.clone(),
            kwnames: s_list(kwnames),
            trait_: s_opt(*trait_),
            dest: *dest,
        },
        RawInstr::Await { promise, dest } => LinkedInstr::Await { promise: *promise, dest: *dest },
        RawInstr::Struct { type_idx, values, dest } => {
            LinkedInstr::Struct { type_idx: *type_idx, values: values.clone(), dest: *dest }
        }
        RawInstr::Enum { type_idx, variant, values, dest } => {
            LinkedInstr::Enum { type_idx: *type_idx, variant: *variant, values: values.clone(), dest: *dest }
        }
        RawInstr::GetField { obj, field, dest } => LinkedInstr::GetField { obj: *obj, field: s(*field), dest: *dest },
        RawInstr::SetField { obj, field, src } => LinkedInstr::SetField { obj: *obj, field: s(*field), src: *src },
        RawInstr::MatchStruct { value, type_idx, dest } => {
            LinkedInstr::MatchStruct { value: *value, type_idx: *type_idx, dest: *dest }
        }
        RawInstr::MatchEnum { value, type_idx, variant, dest } => {
            LinkedInstr::MatchEnum { value: *value, type_idx: *type_idx, variant: *variant, dest: *dest }
        }
        RawInstr::MatchFail => LinkedInstr::MatchFail,
        RawInstr::MatchRange { value, lo, hi, inclusive, dest } => {
            LinkedInstr::MatchRange { value: *value, lo: *lo, hi: *hi, inclusive: *inclusive, dest: *dest }
        }
        RawInstr::Vector { items, dest } => LinkedInstr::Vector { items: items.clone(), dest: *dest },
        RawInstr::Map { pairs, dest } => LinkedInstr::Map { pairs: pairs.clone(), dest: *dest },
        RawInstr::DeferPush => LinkedInstr::DeferPush,
        RawInstr::DeferAdd { closure } => LinkedInstr::DeferAdd { closure: *closure },
        RawInstr::DeferPeek { dest } => LinkedInstr::DeferPeek { dest: *dest },
        RawInstr::DeferPop { dest } => LinkedInstr::DeferPop { dest: *dest },
        RawInstr::DeferScopePop => LinkedInstr::DeferScopePop,
        RawInstr::MatchType { value, type_idx, dest } => {
            LinkedInstr::MatchType { value: *value, type_idx: *type_idx, dest: *dest }
        }
        RawInstr::DeferDepth { dest } => LinkedInstr::DeferDepth { dest: *dest },
        RawInstr::DeferAbove { depth, dest } => LinkedInstr::DeferAbove { depth: *depth, dest: *dest },
        RawInstr::Throw { value } => LinkedInstr::Throw { value: *value },
        RawInstr::Native { native, args, dest } => {
            let (native, atomic) = natives[*native];
            LinkedInstr::Native { native, args: args.clone(), dest: *dest, atomic }
        }
        RawInstr::SharedGet { index, name, mode, dest } => {
            LinkedInstr::SharedGet { index: *index, name: s(*name), working: *mode == 1, dest: *dest }
        }
        RawInstr::SharedSet { index, name, src } => LinkedInstr::SharedSet { index: *index, name: s(*name), src: *src },
        RawInstr::AtomicBegin => LinkedInstr::AtomicBegin,
        RawInstr::AtomicEnd => LinkedInstr::AtomicEnd,
        RawInstr::AtomicAbort => LinkedInstr::AtomicAbort,
        RawInstr::Retry => LinkedInstr::Retry,
    }
}

/// M44 (docs/_archive/contracts/M44_threads.md #7.1): linking refuses a
/// `sharedget` mode other than 0 or 1 -- a runtime error
/// (`RuntimeError.Internal`), like the Python VM's `_link`.
pub fn check_modes(program: &Program) -> Result<(), super::error::RuntimeError> {
    for instr in &program.code {
        let (mode, op) = match instr {
            RawInstr::SharedGet { mode, .. } => (*mode, "sharedget"),
            _ => continue,
        };
        if mode > 1 {
            return Err(super::error::RuntimeError::new(format!("bad mode {mode} for '{op}'")));
        }
    }
    Ok(())
}

fn fuse_comparison_branches(code: &mut [LinkedInstr]) {
    for pc in 0..code.len().saturating_sub(1) {
        let [LinkedInstr::BinOp { op, a, b, dest }, LinkedInstr::Jmpf { cond, target }] = &code[pc..pc + 2] else {
            continue;
        };
        if dest == cond && matches!(op, BinOp::Eq | BinOp::Neq | BinOp::Lt | BinOp::Gt | BinOp::Le | BinOp::Ge) {
            // Keep the jump at its original PC for entries from elsewhere.
            code[pc] = LinkedInstr::CompareBranch { op: op.clone(), a: *a, b: *b, dest: *dest, target: *target };
        }
    }
}

pub fn link(program: &Program) -> decode::FResult<LinkedProgram> {
    let interned: Vec<Rc<str>> = program.strings.iter().map(|s| Rc::from(s.as_str())).collect();
    let constants: Vec<Value> =
        program.constants.iter().map(|c| convert_const(c, &program.strings)).collect::<decode::FResult<_>>()?;
    let types = build_types(&program.types, &interned, program.minor);
    let natives = validate_natives(&program.natives, &program.strings)?;
    let functions = build_functions(&program.functions, &interned);
    let mut code: Vec<LinkedInstr> =
        program.code.iter().map(|i| link_instr(i, &interned, &constants, &functions, &natives, &types)).collect();
    fuse_comparison_branches(&mut code);
    let debug = program.debug.as_ref().map(|d| DebugIndex {
        pcs: d.runs.iter().map(|r| r.0).collect(),
        runs: d.runs.iter().map(|r| (r.1, r.2, r.3)).collect(),
        file_paths: d.files.iter().map(|&i| interned[i].clone()).collect(),
    });
    let builtin_type_count = types.len() - program.types.len();
    Ok(LinkedProgram {
        constants,
        strings: interned,
        meta: program.meta.clone(),
        builtin_type_count,
        types,
        functions,
        code,
        debug,
        handlers: program.handlers.clone(),
    })
}
