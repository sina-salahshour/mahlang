//! Runtime-owned handles and the ABI shared by JIT and AOT code.

use std::ffi::c_void;

use mah_vm::decode::{Addr, Program, RawInstr};

use crate::heap::{Heap, ManagedString};
use crate::method::{self, MethodCall, Target};
use crate::native::{Binary, matches_range, negate};
use crate::value::{Scalar, ScalarValue};

pub(crate) const VERSION: u64 = 11;
pub(crate) const POLL: usize = 0;
pub(crate) const LOAD_STRING: usize = 1;
pub(crate) const LOAD_DECIMAL: usize = 6;
pub(crate) const BINARY: usize = 7;
pub(crate) const NEGATE: usize = 8;
pub(crate) const RECORD: usize = 9;
pub(crate) const ALLOCATE_AGGREGATE: usize = 10;
pub(crate) const INDEX_METHOD: usize = 11;
pub(crate) const MATCH_VALUE: usize = 12;
pub(crate) const TRUTHINESS: usize = 13;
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

pub(crate) struct Context<'a> {
    pub(crate) program: &'a Program,
    pub(crate) heap: &'a mut Heap,
    pub(crate) visitor: Option<&'a mut RootVisitor<'a>>,
    pub(crate) overridden_string_methods: u8,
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
    let ctx = unsafe { &mut *ctx.cast::<Context<'_>>() };
    let slots = unsafe { std::slice::from_raw_parts_mut(frame, count) };
    if let Some(visit) = &mut ctx.visitor {
        // All slots are initialized. Scanning every tagged handle is
        // conservative. Stale values can keep objects alive during this call.
        for slot in &mut *slots {
            if slot.tag == Scalar::HANDLE_TAG {
                visit(pc, slot, ctx.heap);
            }
        }
    }
    let result = match operation {
        POLL => Some(()),
        LOAD_STRING => (|| {
            let value = ctx.program.strings.get(argument)?;
            *slots.get_mut(aux)? = ctx.heap.allocate_string(value, slots.iter().copied())?;
            Some(())
        })(),
        LOAD_DECIMAL => (|| {
            let constant = ctx.program.constants.get(argument)?;
            let ScalarValue::Decimal(value) =
                ScalarValue::from_const(constant, &ctx.program.strings)?
            else {
                return None;
            };
            *slots.get_mut(aux)? = ctx.heap.allocate_decimal(value, slots.iter().copied())?;
            Some(())
        })(),
        BINARY | NEGATE => (|| {
            let left = ScalarValue::from_native(*slots.get(argument)?, ctx.heap);
            let value = match (operation, ctx.program.code.get(pc)?) {
                (BINARY, RawInstr::BinOp { op, .. }) => {
                    let right = ScalarValue::from_native(*slots.get(aux)?, ctx.heap);
                    Binary::decode(op)?.evaluate(ctx.program, &left, &right, ctx.heap, slots, pc)?
                }
                (NEGATE, RawInstr::Neg { .. }) => negate(ctx.program, ctx.heap, &left, pc)?,
                _ => return None,
            }
            .ok()?;
            *slots.get_mut(dest)? = value.into_native(ctx.heap, slots.iter().copied())?;
            Some(())
        })(),
        RECORD => (|| {
            let recv = *slots.get(argument)?;
            let value = match ctx.program.code.get(pc)? {
                RawInstr::GetField { field, .. } => {
                    ctx.heap.get_field(ctx.program, recv, *field)?
                }
                RawInstr::SetField { field, .. } => {
                    let value = ScalarValue::from_native(*slots.get(aux)?, ctx.heap);
                    return ctx.heap.set_field(ctx.program, recv, *field, value);
                }
                RawInstr::MatchStruct { type_idx, .. } => ScalarValue::boolean(
                    ctx.heap
                        .matches_struct(ctx.program, &ScalarValue::Small(recv), *type_idx)?,
                ),
                RawInstr::MatchEnum {
                    type_idx, variant, ..
                } => ScalarValue::boolean(ctx.heap.matches_enum(
                    ctx.program,
                    &ScalarValue::Small(recv),
                    *type_idx,
                    *variant,
                )?),
                _ => return None,
            };
            *slots.get_mut(dest)? = value.into_native(ctx.heap, slots.iter().copied())?;
            Some(())
        })(),
        ALLOCATE_AGGREGATE => (|| {
            // Only frame-local operands reach this helper. Keep the original
            // native slots rooted until allocation has published the result.
            let read = |&addr| read_local(slots, ctx.heap, addr);
            let roots = slots.iter().copied();
            let value = match ctx.program.code.get(pc)? {
                RawInstr::Struct {
                    type_idx, values, ..
                } => {
                    let fields = values.iter().map(read).collect::<Option<_>>()?;
                    ctx.heap
                        .allocate_struct(ctx.program, *type_idx, fields, roots)?
                }
                RawInstr::Enum {
                    type_idx,
                    variant,
                    values,
                    ..
                } => {
                    let fields = values.iter().map(read).collect::<Option<_>>()?;
                    ctx.heap
                        .allocate_enum(ctx.program, *type_idx, *variant, fields, roots)?
                }
                RawInstr::Vector { items, .. } => {
                    let items = items.iter().map(read).collect::<Option<_>>()?;
                    ctx.heap.allocate_vector(items, roots)?
                }
                RawInstr::Map { pairs, .. } => {
                    let pairs = pairs.chunks_exact(2);
                    if !pairs.remainder().is_empty() {
                        return None;
                    }
                    let entries = pairs
                        .map(|pair| Some((read(&pair[0])?, read(&pair[1])?)))
                        .collect::<Option<_>>()?;
                    ctx.heap.allocate_map(entries, roots)?.ok()?
                }
                _ => return None,
            };
            *slots.get_mut(dest)? = value;
            Some(())
        })(),
        INDEX_METHOD => (|| {
            let instruction = ctx.program.code.get(pc)?;
            let call = MethodCall::read(ctx.program, instruction, ctx.heap, |addr| {
                read_local(slots, ctx.heap, addr)
            })?;
            // A registered method must run through the normal call path.
            let Target::Native(qualifier @ Some("Index" | "IndexAssign")) =
                ctx.heap.methods.resolve(ctx.program, ctx.heap, &call)?
            else {
                return None;
            };
            let value = method::call_native(
                ctx.program,
                ctx.heap,
                call,
                qualifier,
                pc,
                slots.iter().copied(),
            )?
            .ok()?;
            *slots.get_mut(dest)? = value.into_native(ctx.heap, slots.iter().copied())?;
            Some(())
        })(),
        MATCH_VALUE => (|| {
            let read = |addr| read_local(slots, ctx.heap, addr);
            let matched = match ctx.program.code.get(pc)? {
                RawInstr::MatchRange {
                    value,
                    lo,
                    hi,
                    inclusive,
                    ..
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
                    matches_range(&value, lo.as_ref(), hi.as_ref(), *inclusive, ctx.heap)
                }
                RawInstr::MatchType {
                    value, type_idx, ..
                } => ctx
                    .heap
                    .matches_type(ctx.program, &read(*value)?, *type_idx)?,
                _ => return None,
            };
            *slots.get_mut(dest)? = Scalar::boolean(matched);
            Some(())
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
        _ => (|| {
            let method = StringMethod::from_operation(operation)?;
            if ctx.overridden_string_methods & method.mask() != 0 {
                return None;
            }
            let recv = ctx.heap.string_object(*slots.get(argument)?)?;
            let arg = if matches!(method, StringMethod::Len) {
                None
            } else {
                Some(ctx.heap.string(*slots.get(aux)?)?)
            };
            let value = method.evaluate(recv, arg)?.small()?;
            *slots.get_mut(dest)? = value;
            Some(())
        })(),
    };
    u8::from(result.is_some())
}

fn read_local(slots: &[Scalar], heap: &Heap, (depth, slot): Addr) -> Option<ScalarValue> {
    if depth != 0 {
        return None;
    }
    let value = *slots.get(usize::try_from(slot).ok()?)?;
    Some(ScalarValue::from_native(value, heap))
}
