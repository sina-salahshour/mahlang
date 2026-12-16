//! Runtime-owned handles and the ABI shared by JIT and AOT code.

use std::ffi::c_void;

use mah_vm::decode::{Addr, Program, RawInstr};

use crate::call::Arguments;
use crate::frame::Closure;
use crate::heap::{Heap, ManagedString};
use crate::method::{self, MethodCall, Target};
use crate::native::{Backend, Binary, NativeArgs, NativeFunction, matches_range, negate};
use crate::value::{Scalar, ScalarValue};
use crate::{Execution, RuntimeFault};

pub(crate) const VERSION: u64 = 19;
pub(crate) const POLL: usize = 0;
pub(crate) const LOAD_STRING: usize = 1;
pub(crate) const LOAD_DECIMAL: usize = 6;
pub(crate) const BINARY: usize = 7;
pub(crate) const NEGATE: usize = 8;
pub(crate) const RECORD: usize = 9;
pub(crate) const ALLOCATE_AGGREGATE: usize = 10;
pub(crate) const CALL_METHOD: usize = 11;
pub(crate) const MATCH_VALUE: usize = 12;
pub(crate) const TRUTHINESS: usize = 13;
pub(crate) const COPY_CAPTURED: usize = 14;
pub(crate) const CALL: usize = 15;
pub(crate) const MAKE_CLOSURE: usize = 16;
pub(crate) const VALUE_NATIVE: usize = 17;
pub(crate) const TRUTH_FALSE: u8 = 1;
pub(crate) const TRUTH_TRUE: u8 = 2;
pub(crate) const UNSET_TAG: u64 = u64::MAX;

#[derive(Clone, Copy)]
pub(crate) enum StringMethod {
    Len,
    StartsWith,
    EndsWith,
    Contains,
}

impl StringMethod {
    pub(crate) fn decode(name: &str) -> Option<Self> {
        Some(match name {
            "len" => Self::Len,
            "starts_with" => Self::StartsWith,
            "ends_with" => Self::EndsWith,
            "contains" => Self::Contains,
            _ => return None,
        })
    }

    pub(crate) fn mask(self) -> u8 {
        1 << (self as u8)
    }

    pub(crate) fn evaluate(self, recv: &ManagedString, arg: Option<&str>) -> Option<ScalarValue> {
        if let Self::Len = self {
            let payload = i64::try_from(recv.char_count()).ok()?;
            return Some(ScalarValue::Small(Scalar {
                payload,
                tag: Scalar::NUMBER_TAG,
            }));
        }
        let arg = arg?;
        let recv = recv.text.as_ref();
        let matched = match self {
            Self::StartsWith => recv.starts_with(arg),
            Self::EndsWith => recv.ends_with(arg),
            Self::Contains => recv.contains(arg),
            Self::Len => unreachable!(),
        };
        Some(ScalarValue::boolean(matched))
    }
}

impl StringMethod {
    #[cfg(feature = "jit")]
    pub(crate) fn operation(self) -> usize {
        2 + self as usize
    }

    fn from_operation(operation: usize) -> Option<Self> {
        match operation {
            2 => Some(Self::Len),
            3 => Some(Self::StartsWith),
            4 => Some(Self::EndsWith),
            5 => Some(Self::Contains),
            _ => None,
        }
    }
}

pub(crate) type Helper =
    unsafe extern "C" fn(*mut c_void, *mut Scalar, usize, usize, usize, usize, usize, usize) -> u8;
pub(crate) type EntryPoint =
    unsafe extern "C" fn(*mut Scalar, *mut c_void, Helper, Option<Helper>) -> usize;

/// The visitor can update a handle in its registered frame slot. A
/// visitor that moves objects must apply the same relocation to all aliases.
pub(crate) type RootVisitor<'a> = dyn FnMut(usize, &mut Scalar, &mut Heap) + 'a;

pub(crate) enum CallFailure {
    Unsupported,
    Fault(RuntimeFault),
}

pub(crate) struct Context<'a, 'backend> {
    pub(crate) program: &'a Program,
    pub(crate) heap: &'a mut Heap,
    pub(crate) backend: &'backend mut Backend,
    pub(crate) depth: usize,
    pub(crate) parent: Option<Scalar>,
    pub(crate) captured: Option<Scalar>,
    pub(crate) visitor: Option<&'a mut RootVisitor<'a>>,
    pub(crate) overridden_string_methods: u8,
    pub(crate) call_failure: Option<CallFailure>,
}

impl Context<'_, '_> {
    pub(crate) fn publish_frame(&mut self, slots: &[Scalar]) -> Option<()> {
        if let Some(frame) = self.captured {
            let (_, locals) = slots.split_last()?;
            let values = locals
                .iter()
                .map(|&value| ScalarValue::from_native(value, self.heap))
                .collect();
            *self.heap.frame_slots_mut(frame)? = values;
        }
        Some(())
    }

    fn reload_frame(&mut self, slots: &mut [Scalar]) -> Option<()> {
        if let Some(frame) = self.captured {
            let values = self.heap.lexical_slots(frame, 1)?.to_vec();
            for (index, value) in values.into_iter().enumerate() {
                self.write(slots, (0, u64::try_from(index).ok()?), value)?;
            }
            self.heap.frame_slots_mut(frame)?.clear();
        }
        Some(())
    }

    fn read(&self, slots: &[Scalar], (depth, slot): Addr) -> Option<ScalarValue> {
        let index = usize::try_from(slot).ok()?;
        if depth == 0 {
            return Some(ScalarValue::from_native(*slots.get(index)?, self.heap));
        }
        self.heap
            .lexical_slots(self.parent?, depth)?
            .get(index)
            .cloned()
    }

    fn write(
        &mut self,
        slots: &mut [Scalar],
        (depth, slot): Addr,
        value: ScalarValue,
    ) -> Option<()> {
        let index = usize::try_from(slot).ok()?;
        if depth == 0 {
            *slots.get_mut(index)? =
                value.into_native(self.heap, roots(slots, self.parent, self.captured))?;
        } else {
            *self.heap.lexical_slot_mut(self.parent?, depth, index)? = value;
        }
        Some(())
    }
    fn finish_call(
        &mut self,
        slots: &mut [Scalar],
        dest: Addr,
        result: Execution<ScalarValue>,
    ) -> Option<()> {
        // A callee may already have mutated the heap. Stop this invocation
        // on failure so the continuation never retries it.
        self.call_failure = Some(match result {
            Some(Ok(value)) => {
                if self.write(slots, dest, value).is_some() {
                    return Some(());
                }
                CallFailure::Unsupported
            }
            Some(Err(fault)) => CallFailure::Fault(fault),
            None => CallFailure::Unsupported,
        });
        None
    }

    fn invoke(
        &mut self,
        slots: &mut [Scalar],
        dest: Addr,
        closure: Closure,
        args: Arguments,
    ) -> Option<()> {
        // A moving visitor cannot update suspended caller roots through
        // the current ABI.
        if self.visitor.is_some() {
            return None;
        }
        self.publish_frame(slots)?;
        let result = self
            .heap
            .with_roots(roots(slots, self.parent, self.captured), |heap| {
                self.backend
                    .call_values_at_depth(self.program, closure, args, heap, self.depth + 1)
            });
        // Store the returned value before reboxing any captured Decimals so
        // the return register roots handles during the reload.
        self.finish_call(slots, dest, result)?;
        if self.reload_frame(slots).is_none() {
            self.call_failure = Some(CallFailure::Unsupported);
            return None;
        }
        Some(())
    }

    fn call_method(&mut self, slots: &mut [Scalar], pc: usize, dest: usize) -> Option<()> {
        slots.get(dest)?;
        let dest = (0, u64::try_from(dest).ok()?);
        let instruction = self.program.code.get(pc)?;
        let call = MethodCall::read(self.program, instruction, self.heap, |addr| {
            self.read(slots, addr)
        })?;
        match self.heap.methods.resolve(self.program, self.heap, &call)? {
            Target::Registered(closure, include_receiver) => {
                let args = if include_receiver {
                    call.args.with_receiver(call.recv)
                } else {
                    call.args
                };
                self.invoke(slots, dest, closure, args)
            }
            Target::Native(qualifier) => {
                let result = method::call_native(
                    self.program,
                    self.heap,
                    call,
                    qualifier,
                    pc,
                    roots(slots, self.parent, self.captured),
                );
                self.finish_call(slots, dest, result)
            }
        }
    }
}

fn roots(
    slots: &[Scalar],
    parent: Option<Scalar>,
    captured: Option<Scalar>,
) -> impl Iterator<Item = Scalar> + '_ {
    slots.iter().copied().chain(parent).chain(captured)
}

pub(crate) unsafe extern "C" fn helper(
    ctx: *mut c_void,
    frame: *mut Scalar,
    count: usize,
    pc: usize,
    operation: usize,
    argument: usize,
    aux: usize,
    dest: usize,
) -> u8 {
    // SAFETY: the entry point is called with an exclusive Context and
    // initialized frame of exactly count slots. LLVM suspends accesses to
    // both until this synchronous helper returns.
    let ctx = unsafe { &mut *ctx.cast::<Context<'_, '_>>() };
    let slots = unsafe { std::slice::from_raw_parts_mut(frame, count) };
    if let Some(visit) = &mut ctx.visitor {
        // All slots are initialized. Scanning every tagged handle is
        // conservative. Stale values can keep objects alive during this call.
        for slot in slots
            .iter_mut()
            .chain(ctx.parent.iter_mut())
            .chain(ctx.captured.iter_mut())
        {
            if slot.tag == Scalar::HANDLE_TAG {
                visit(pc, slot, ctx.heap);
            }
        }
    }
    let result = match operation {
        POLL => Some(()),
        LOAD_STRING => (|| {
            let value = ctx.program.strings.get(argument)?;
            *slots.get_mut(aux)? = ctx
                .heap
                .allocate_string(value, roots(slots, ctx.parent, ctx.captured))?;
            Some(())
        })(),
        LOAD_DECIMAL => (|| {
            let constant = ctx.program.constants.get(argument)?;
            let ScalarValue::Decimal(value) =
                ScalarValue::from_const(constant, &ctx.program.strings)?
            else {
                return None;
            };
            *slots.get_mut(aux)? = ctx
                .heap
                .allocate_decimal(value, roots(slots, ctx.parent, ctx.captured))?;
            Some(())
        })(),
        BINARY | NEGATE => (|| {
            let (value, dest) = match (operation, ctx.program.code.get(pc)?) {
                (BINARY, RawInstr::BinOp { op, a, b, dest }) => {
                    let left = ctx.read(slots, *a)?;
                    let right = ctx.read(slots, *b)?;
                    let value = Binary::decode(op)?
                        .evaluate(
                            ctx.program,
                            &left,
                            &right,
                            ctx.heap,
                            roots(slots, ctx.parent, ctx.captured),
                            pc,
                        )?
                        .ok()?;
                    (value, *dest)
                }
                (NEGATE, RawInstr::Neg { a, dest }) => {
                    let src = ctx.read(slots, *a)?;
                    (negate(ctx.program, ctx.heap, &src, pc)?.ok()?, *dest)
                }
                _ => return None,
            };
            ctx.write(slots, dest, value)
        })(),
        RECORD => (|| {
            let read = |addr| ctx.read(slots, addr);
            let (value, dest) = match ctx.program.code.get(pc)? {
                RawInstr::GetField { obj, field, dest } => {
                    let recv = read(*obj)?.small()?;
                    (ctx.heap.get_field(ctx.program, recv, *field)?, *dest)
                }
                RawInstr::SetField { obj, field, src } => {
                    let recv = read(*obj)?.small()?;
                    let value = read(*src)?;
                    return ctx.heap.set_field(ctx.program, recv, *field, value);
                }
                RawInstr::MatchStruct {
                    value,
                    type_idx,
                    dest,
                } => {
                    let matched =
                        ctx.heap
                            .matches_struct(ctx.program, &read(*value)?, *type_idx)?;
                    (ScalarValue::boolean(matched), *dest)
                }
                RawInstr::MatchEnum {
                    value,
                    type_idx,
                    variant,
                    dest,
                } => {
                    let matched =
                        ctx.heap
                            .matches_enum(ctx.program, &read(*value)?, *type_idx, *variant)?;
                    (ScalarValue::boolean(matched), *dest)
                }
                _ => return None,
            };
            ctx.write(slots, dest, value)
        })(),
        ALLOCATE_AGGREGATE => (|| {
            // Source values and their lexical environment stay rooted until
            // the entire aggregate is ready to publish to the destination.
            let read = |&addr| ctx.read(slots, addr);
            let roots = roots(slots, ctx.parent, ctx.captured);
            let (value, dest) = match ctx.program.code.get(pc)? {
                RawInstr::Struct {
                    type_idx,
                    values,
                    dest,
                } => {
                    let fields = values.iter().map(read).collect::<Option<_>>()?;
                    (
                        ctx.heap
                            .allocate_struct(ctx.program, *type_idx, fields, roots)?,
                        *dest,
                    )
                }
                RawInstr::Enum {
                    type_idx,
                    variant,
                    values,
                    dest,
                } => {
                    let fields = values.iter().map(read).collect::<Option<_>>()?;
                    (
                        ctx.heap
                            .allocate_enum(ctx.program, *type_idx, *variant, fields, roots)?,
                        *dest,
                    )
                }
                RawInstr::Vector { items, dest } => {
                    let items = items.iter().map(read).collect::<Option<_>>()?;
                    (ctx.heap.allocate_vector(items, roots)?, *dest)
                }
                RawInstr::Map { pairs, dest } => {
                    let pairs = pairs.chunks_exact(2);
                    if !pairs.remainder().is_empty() {
                        return None;
                    }
                    let entries = pairs
                        .map(|pair| Some((read(&pair[0])?, read(&pair[1])?)))
                        .collect::<Option<_>>()?;
                    (ctx.heap.allocate_map(entries, roots)?.ok()?, *dest)
                }
                _ => return None,
            };
            ctx.write(slots, dest, ScalarValue::Small(value))
        })(),
        CALL_METHOD => ctx.call_method(slots, pc, dest),
        MATCH_VALUE => (|| {
            let read = |addr| ctx.read(slots, addr);
            let (matched, dest) = match ctx.program.code.get(pc)? {
                RawInstr::MatchRange {
                    value,
                    lo,
                    hi,
                    inclusive,
                    dest,
                } => {
                    let value = read(*value)?;
                    let lo = match lo {
                        Some(addr) => Some(read(*addr)?),
                        None => None,
                    };
                    let hi = match hi {
                        Some(addr) => Some(read(*addr)?),
                        None => None,
                    };
                    (
                        matches_range(&value, lo.as_ref(), hi.as_ref(), *inclusive, ctx.heap),
                        *dest,
                    )
                }
                RawInstr::MatchType {
                    value,
                    type_idx,
                    dest,
                } => (
                    ctx.heap
                        .matches_type(ctx.program, &read(*value)?, *type_idx)?,
                    *dest,
                ),
                _ => return None,
            };
            ctx.write(slots, dest, ScalarValue::boolean(matched))
        })(),
        TRUTHINESS => {
            return match slots
                .get(argument)
                .and_then(|&value| ctx.heap.truthy(value))
            {
                Some(false) => TRUTH_FALSE,
                Some(true) => TRUTH_TRUE,
                None => 0,
            };
        }
        COPY_CAPTURED => (|| {
            let (value, dest) = match ctx.program.code.get(pc)? {
                RawInstr::Move { src, dest } => (ctx.read(slots, *src)?, *dest),
                RawInstr::Ret { value } => {
                    (ctx.read(slots, *value)?, (0, u64::try_from(dest).ok()?))
                }
                RawInstr::LoadType { kind, index, dest } => (
                    ScalarValue::Small(Scalar::type_value(*kind, *index)?),
                    *dest,
                ),
                _ => return None,
            };
            ctx.write(slots, dest, value)
        })(),
        CALL => (|| {
            slots.get(dest)?;
            let dest = (0, u64::try_from(dest).ok()?);
            let instruction = ctx.program.code.get(pc)?;
            let (callee, args) = Arguments::read(ctx.program, instruction, ctx.heap, |addr| {
                ctx.read(slots, addr)
            })?;
            let closure = ctx.heap.closure(callee.small()?)?;
            ctx.invoke(slots, dest, closure, args)
        })(),
        MAKE_CLOSURE => (|| {
            if ctx.visitor.is_some() {
                return None;
            }
            let RawInstr::Closure { func, dest } = ctx.program.code.get(pc)? else {
                return None;
            };
            if ctx.captured.is_none() {
                ctx.captured = Some(
                    ctx.heap
                        .allocate_frame(ctx.parent, roots(slots, ctx.parent, ctx.captured))?,
                );
            }
            let closure = Closure {
                function: *func,
                parent: ctx.captured,
            };
            let value = ctx
                .heap
                .allocate_closure(closure, roots(slots, ctx.parent, ctx.captured))?;
            ctx.write(slots, *dest, ScalarValue::Small(value))
        })(),
        VALUE_NATIVE => (|| {
            let RawInstr::Native {
                native,
                args,
                dest: target,
            } = ctx.program.code.get(pc)?
            else {
                return None;
            };
            let NativeFunction::Value(op) = NativeFunction::decode(ctx.program, *native)? else {
                return None;
            };
            let args = NativeArgs::decode(args)?.try_map(|src| ctx.read(slots, src))?;
            let result = op.evaluate(
                ctx.program,
                ctx.heap,
                args.as_ref(),
                roots(slots, ctx.parent, ctx.captured),
                pc,
            );
            let target = target.unwrap_or((0, u64::try_from(dest).ok()?));
            ctx.finish_call(slots, target, result)
        })(),
        _ => (|| {
            let method = StringMethod::from_operation(operation)?;
            let fast_result = (|| {
                if ctx.overridden_string_methods & method.mask() != 0 {
                    return None;
                }
                let recv = ctx.heap.string_object(*slots.get(argument)?)?;
                let arg = if matches!(method, StringMethod::Len) {
                    None
                } else {
                    Some(ctx.heap.string(*slots.get(aux)?)?)
                };
                method.evaluate(recv, arg)?.small()
            })();
            if let Some(value) = fast_result {
                *slots.get_mut(dest)? = value;
                Some(())
            } else {
                ctx.call_method(slots, pc, dest)
            }
        })(),
    };
    u8::from(result.is_some())
}
