//! Optional function-entry LLVM tier for bounded, scalar bytecode regions.

#[cfg(feature = "jit")]
use std::collections::BTreeMap;
use std::collections::HashMap;
use std::ffi::CString;
#[cfg(feature = "jit")]
use std::fmt::Write as _;

use mah_vm::decimal::Decimal;
#[cfg(feature = "jit")]
use mah_vm::decode::FunctionDecl;
use mah_vm::decode::Program;
use mah_vm::decode::{Addr, BinOp, RawInstr};

use crate::abi::{self, Context, EntryPoint, RootVisitor, StringMethod};
#[cfg(feature = "aot-runner")]
use crate::aot::NativeImage;
use crate::heap::Heap;
#[cfg(feature = "jit")]
use crate::orc::OrcJit;
use crate::value::{Scalar, ScalarValue, scalar_roots};

const SLOT_LIMIT: usize = 256;
#[cfg(feature = "jit")]
const INSTRUCTION_LIMIT: usize = 256;
const FUNCTION_LIMIT: usize = 64;

#[derive(Clone)]
enum Instruction {
    Copy {
        src: usize,
        dest: usize,
    },
    Constant {
        value: Scalar,
        dest: usize,
    },
    DecimalConstant {
        value: Decimal,
        dest: usize,
    },
    StringConstant {
        index: usize,
        dest: usize,
    },
    Not {
        src: usize,
        dest: usize,
    },
    Neg {
        src: usize,
        dest: usize,
    },
    Binary {
        op: Binary,
        a: usize,
        b: usize,
        dest: usize,
    },
    Jump {
        target: usize,
    },
    JumpFalse {
        cond: usize,
        target: usize,
    },
    JumpIfSet {
        param: usize,
        target: usize,
    },
    Closure {
        function: usize,
        dest: usize,
    },
    Call {
        callee: usize,
    },
    StringMethod {
        op: StringMethod,
        recv: usize,
        arg: Option<usize>,
    },
    Struct {
        type_index: usize,
        dest: usize,
    },
    Enum {
        type_index: usize,
        variant: usize,
        values: Vec<usize>,
        dest: usize,
    },
    MatchStruct {
        recv: usize,
        type_index: usize,
        dest: usize,
    },
    MatchEnum {
        recv: usize,
        type_index: usize,
        variant: usize,
        dest: usize,
    },
    MatchRange {
        value: usize,
        lo: Option<usize>,
        hi: Option<usize>,
        inclusive: bool,
        dest: usize,
    },
    MatchType {
        recv: usize,
        type_index: usize,
        dest: usize,
    },
    Vector {
        items: Vec<usize>,
        dest: usize,
    },
    Map {
        pairs: Vec<usize>,
        dest: usize,
    },
    GetField {
        recv: usize,
        name: usize,
        dest: usize,
    },
    SetField {
        recv: usize,
        name: usize,
        src: usize,
    },
    ReturnValue {
        dest: usize,
    },
    Return {
        slot: usize,
    },
}

#[derive(Clone, Copy)]
pub(crate) enum Binary {
    Add,
    Sub,
    Mul,
    Div,
    Idiv,
    Mod,
    Pow,
    Eq,
    Neq,
    And,
    Or,
    Lt,
    Le,
    Gt,
    Ge,
}

impl Binary {
    pub(crate) fn decode(op: &BinOp) -> Option<Self> {
        Some(match op {
            BinOp::Add => Self::Add,
            BinOp::Sub => Self::Sub,
            BinOp::Mul => Self::Mul,
            BinOp::Div => Self::Div,
            BinOp::Idiv => Self::Idiv,
            BinOp::Mod => Self::Mod,
            BinOp::Pow => Self::Pow,
            BinOp::Eq => Self::Eq,
            BinOp::Neq => Self::Neq,
            BinOp::And => Self::And,
            BinOp::Or => Self::Or,
            BinOp::Lt => Self::Lt,
            BinOp::Le => Self::Le,
            BinOp::Gt => Self::Gt,
            BinOp::Ge => Self::Ge,
        })
    }

    pub(crate) fn evaluate(
        self,
        a: &ScalarValue,
        b: &ScalarValue,
        heap: &mut Heap,
        roots: &[Scalar],
    ) -> Option<ScalarValue> {
        if matches!(self, Self::And | Self::Or) {
            let (a, b) = (a.truthy(heap)?, b.truthy(heap)?);
            return Some(ScalarValue::boolean(if matches!(self, Self::And) {
                a && b
            } else {
                a || b
            }));
        }
        if matches!(self, Self::Eq | Self::Neq) {
            let equal = match (a.number(), b.number()) {
                (Some(a), Some(b)) => a == b,
                (None, None) => match (a, b) {
                    (ScalarValue::Small(a), ScalarValue::Small(b)) if a.tag == b.tag => {
                        if a.tag == Scalar::HANDLE_TAG {
                            match (heap.string(*a), heap.string(*b)) {
                                (Some(a), Some(b)) => a == b,
                                _ => a.payload == b.payload,
                            }
                        } else {
                            a.payload == b.payload
                        }
                    }
                    (ScalarValue::LocalFunction(a), ScalarValue::LocalFunction(b)) => a == b,
                    _ => false,
                },
                _ => false,
            };
            return Some(ScalarValue::boolean(if matches!(self, Self::Eq) {
                equal
            } else {
                !equal
            }));
        }
        if matches!(self, Self::Lt | Self::Le | Self::Gt | Self::Ge) {
            let ordering = match (a.number(), b.number()) {
                (Some(a), Some(b)) => a.cmp(&b),
                (None, None) => match (a, b) {
                    (ScalarValue::Small(a), ScalarValue::Small(b))
                        if a.tag == Scalar::HANDLE_TAG && b.tag == Scalar::HANDLE_TAG =>
                    {
                        heap.string(*a)?.cmp(heap.string(*b)?)
                    }
                    _ => return None,
                },
                _ => return None,
            };
            use std::cmp::Ordering;
            return Some(ScalarValue::boolean(match self {
                Self::Lt => ordering == Ordering::Less,
                Self::Le => ordering != Ordering::Greater,
                Self::Gt => ordering == Ordering::Greater,
                Self::Ge => ordering != Ordering::Less,
                _ => unreachable!(),
            }));
        }
        if matches!(self, Self::Mul) {
            let repeated = match (a, b) {
                (ScalarValue::Small(value), count)
                    if value.tag == Scalar::HANDLE_TAG
                        && let (Some(text), Some(count)) =
                            (heap.string(*value), count.number()) =>
                {
                    Some((text.to_owned(), count))
                }
                (count, ScalarValue::Small(value))
                    if value.tag == Scalar::HANDLE_TAG
                        && let (Some(count), Some(text)) =
                            (count.number(), heap.string(*value)) =>
                {
                    Some((text.to_owned(), count))
                }
                _ => None,
            };
            if let Some((text, count)) = repeated {
                if !count.is_integer() {
                    return None;
                }
                let count = usize::try_from(count.to_i64().unwrap_or(0).max(0)).ok()?;
                let capacity = text.len().checked_mul(count)?;
                let mut output = String::new();
                output.try_reserve_exact(capacity).ok()?;
                for _ in 0..count {
                    output.push_str(&text);
                }
                return Some(ScalarValue::Small(
                    heap.allocate_string(&output, roots.iter().copied())?,
                ));
            }
        }
        if matches!(self, Self::Add)
            && let (ScalarValue::Small(a), ScalarValue::Small(b)) = (a, b)
            && let (Some(a), Some(b)) = (heap.string(*a), heap.string(*b))
        {
            let joined = format!("{a}{b}");
            return Some(ScalarValue::Small(
                heap.allocate_string(&joined, roots.iter().copied())?,
            ));
        }
        let (a, b) = (a.number()?, b.number()?);
        let value = match self {
            Self::Add => a.add(&b),
            Self::Sub => a.sub(&b),
            Self::Mul => a.mul(&b),
            Self::Div => a.div(&b),
            Self::Idiv => a.idiv(&b),
            Self::Mod => a.rem(&b),
            Self::Pow => a.pow(&b),
            Self::Eq | Self::Neq | Self::And | Self::Or => unreachable!(),
            Self::Lt | Self::Le | Self::Gt | Self::Ge => unreachable!(),
        };
        Some(ScalarValue::from_number(value.ok()?))
    }
}

pub(crate) fn matches_range(
    value: &ScalarValue,
    lo: Option<&ScalarValue>,
    hi: Option<&ScalarValue>,
    inclusive: bool,
    heap: &Heap,
) -> bool {
    use std::cmp::Ordering;

    let compare = |left: &ScalarValue, right: &ScalarValue| -> Option<Ordering> {
        match (left.number(), right.number()) {
            (Some(left), Some(right)) => Some(left.cmp(&right)),
            (None, None) => match (left, right) {
                (ScalarValue::Small(left), ScalarValue::Small(right))
                    if left.tag == Scalar::HANDLE_TAG && right.tag == Scalar::HANDLE_TAG =>
                {
                    Some(heap.string(*left)?.cmp(heap.string(*right)?))
                }
                _ => None,
            },
            _ => None,
        }
    };

    if let Some(lo) = lo
        && !matches!(compare(lo, value), Some(Ordering::Less | Ordering::Equal))
    {
        return false;
    }
    if let Some(hi) = hi {
        return matches!(
            compare(value, hi),
            Some(Ordering::Less | Ordering::Equal) if inclusive
        ) || matches!(compare(value, hi), Some(Ordering::Less) if !inclusive);
    }
    value.number().is_some()
        || matches!(value, ScalarValue::Small(v) if v.tag == Scalar::HANDLE_TAG && heap.string(*v).is_some())
}

const GUARD_EXIT: usize = 1 << (usize::BITS - 1);

/// Walk original instruction PCs, validating frame addresses and each edge.
#[cfg(feature = "jit")]
fn region(program: &Program, entry: usize, slots: usize) -> Option<BTreeMap<usize, Instruction>> {
    if slots > SLOT_LIMIT {
        return None;
    }
    let slot = |addr: Addr| {
        let index = usize::try_from(addr.1).ok()?;
        (addr.0 == 0 && index < slots).then_some(index)
    };
    let mut instructions = BTreeMap::new();
    let mut pending = vec![entry];
    while let Some(pc) = pending.pop() {
        if instructions.contains_key(&pc) {
            continue;
        }
        if instructions.len() == INSTRUCTION_LIMIT
            || program
                .handlers
                .iter()
                .any(|h| (h.start..h.end).contains(&pc))
        {
            return None;
        }
        let decoded = decode_instruction(program, pc, slot)?;
        match decoded {
            Instruction::Return { .. } => {}
            Instruction::Jump { target } => pending.push(target),
            Instruction::JumpFalse { target, .. } | Instruction::JumpIfSet { target, .. } => {
                pending.push(target);
                pending.push(pc + 1);
            }
            _ => pending.push(pc + 1),
        }
        instructions.insert(pc, decoded);
    }
    Some(instructions)
}

fn decode_instruction(
    program: &Program,
    pc: usize,
    slot: impl Fn(Addr) -> Option<usize>,
) -> Option<Instruction> {
    Some(match program.code.get(pc)? {
        RawInstr::Move { src, dest } => Instruction::Copy {
            src: slot(*src)?,
            dest: slot(*dest)?,
        },
        RawInstr::Loadk { k, dest } => {
            let dest = slot(*dest)?;
            match program.constants.get(*k)? {
                mah_vm::decode::Const::Str(index) => Instruction::StringConstant {
                    index: *index,
                    dest,
                },
                value => match ScalarValue::from_const(value, &program.strings)? {
                    ScalarValue::Small(value) => Instruction::Constant { value, dest },
                    ScalarValue::Decimal(value) => Instruction::DecimalConstant { value, dest },
                    ScalarValue::LocalFunction(_) => return None,
                },
            }
        }
        RawInstr::Not { a, dest } => Instruction::Not {
            src: slot(*a)?,
            dest: slot(*dest)?,
        },
        RawInstr::Neg { a, dest } => Instruction::Neg {
            src: slot(*a)?,
            dest: slot(*dest)?,
        },
        RawInstr::Jmp { target } => Instruction::Jump { target: *target },
        RawInstr::Jmpf { cond, target } => Instruction::JumpFalse {
            cond: slot(*cond)?,
            target: *target,
        },
        RawInstr::Jmpset { param, target } => Instruction::JumpIfSet {
            param: slot(*param)?,
            target: *target,
        },
        RawInstr::BinOp { op, a, b, dest } => Instruction::Binary {
            op: Binary::decode(op)?,
            a: slot(*a)?,
            b: slot(*b)?,
            dest: slot(*dest)?,
        },
        RawInstr::Closure { func, dest } => Instruction::Closure {
            function: *func,
            dest: slot(*dest)?,
        },
        RawInstr::Call { callee, args } => {
            for addr in args {
                slot(*addr)?;
            }
            Instruction::Call {
                callee: slot(*callee)?,
            }
        }
        RawInstr::CallMethod {
            recv,
            name,
            args,
            trait_: None,
        } => {
            let op = StringMethod::decode(program.strings.get(*name)?)?;
            let arg = match (op, args.as_slice()) {
                (StringMethod::Len, []) => None,
                (StringMethod::Len, _) => return None,
                (_, [arg]) => Some(slot(*arg)?),
                _ => return None,
            };
            Instruction::StringMethod {
                op,
                recv: slot(*recv)?,
                arg,
            }
        }
        RawInstr::Struct {
            type_idx,
            values,
            dest,
        } => {
            for addr in values {
                slot(*addr)?;
            }
            Instruction::Struct {
                type_index: *type_idx,
                dest: slot(*dest)?,
            }
        }
        RawInstr::Enum {
            type_idx,
            variant,
            values,
            dest,
        } => {
            let values = values
                .iter()
                .map(|addr| slot(*addr))
                .collect::<Option<Vec<_>>>()?;
            Instruction::Enum {
                type_index: *type_idx,
                variant: *variant,
                values,
                dest: slot(*dest)?,
            }
        }
        RawInstr::GetField { obj, field, dest } => Instruction::GetField {
            recv: slot(*obj)?,
            name: *field,
            dest: slot(*dest)?,
        },
        RawInstr::SetField { obj, field, src } => Instruction::SetField {
            recv: slot(*obj)?,
            name: *field,
            src: slot(*src)?,
        },
        RawInstr::MatchStruct {
            value,
            type_idx,
            dest,
        } => Instruction::MatchStruct {
            recv: slot(*value)?,
            type_index: *type_idx,
            dest: slot(*dest)?,
        },
        RawInstr::MatchEnum {
            value,
            type_idx,
            variant,
            dest,
        } => Instruction::MatchEnum {
            recv: slot(*value)?,
            type_index: *type_idx,
            variant: *variant,
            dest: slot(*dest)?,
        },
        RawInstr::MatchRange {
            value,
            lo,
            hi,
            inclusive,
            dest,
        } => Instruction::MatchRange {
            value: slot(*value)?,
            lo: match lo {
                Some(value) => Some(slot(*value)?),
                None => None,
            },
            hi: match hi {
                Some(value) => Some(slot(*value)?),
                None => None,
            },
            inclusive: *inclusive,
            dest: slot(*dest)?,
        },
        RawInstr::MatchType {
            value,
            type_idx,
            dest,
        } => Instruction::MatchType {
            recv: slot(*value)?,
            type_index: *type_idx,
            dest: slot(*dest)?,
        },
        RawInstr::Vector { items, dest } => Instruction::Vector {
            items: items
                .iter()
                .map(|addr| slot(*addr))
                .collect::<Option<Vec<_>>>()?,
            dest: slot(*dest)?,
        },
        RawInstr::Map { pairs, dest } => {
            if pairs.len() % 2 != 0 {
                return None;
            }
            Instruction::Map {
                pairs: pairs
                    .iter()
                    .map(|addr| slot(*addr))
                    .collect::<Option<Vec<_>>>()?,
                dest: slot(*dest)?,
            }
        }
        RawInstr::Retval { dest } => Instruction::ReturnValue { dest: slot(*dest)? },
        RawInstr::Ret { value } => Instruction::Return {
            slot: slot(*value)?,
        },
        _ => return None,
    })
}

fn resume(
    backend: &mut Backend,
    program: &Program,
    mut pc: usize,
    mut frame: Vec<ScalarValue>,
    heap: &mut Heap,
    depth: usize,
    visitor_active: bool,
) -> Option<ScalarValue> {
    let mut retval = frame.pop().filter(|value| {
        value
            .small()
            .is_some_and(|value| value.tag != abi::UNSET_TAG)
    });
    let slots = frame.len();
    let slot = |addr: Addr| {
        let index = usize::try_from(addr.1).ok()?;
        (addr.0 == 0 && index < slots).then_some(index)
    };
    loop {
        match decode_instruction(program, pc, slot)? {
            Instruction::Copy { src, dest } => frame[dest] = frame[src].clone(),
            Instruction::Constant { value, dest } => frame[dest] = ScalarValue::Small(value),
            Instruction::DecimalConstant { value, dest } => {
                frame[dest] = ScalarValue::Decimal(value)
            }
            Instruction::StringConstant { index, dest } => {
                let value = heap.allocate_string(
                    program.strings.get(index)?,
                    scalar_roots(&frame, retval.as_ref()),
                )?;
                frame[dest] = ScalarValue::Small(value);
            }
            Instruction::Not { src, dest } => {
                frame[dest] = ScalarValue::boolean(!frame[src].truthy(heap)?)
            }
            Instruction::Neg { src, dest } => {
                frame[dest] = ScalarValue::from_number(frame[src].number()?.neg().ok()?);
            }
            Instruction::Binary { op, a, b, dest } => {
                let (left, right) = (frame[a].clone(), frame[b].clone());
                let roots = scalar_roots(&frame, retval.as_ref()).collect::<Vec<_>>();
                frame[dest] = op.evaluate(&left, &right, heap, &roots)?
            }
            Instruction::Jump { target } => {
                pc = target;
                continue;
            }
            Instruction::JumpFalse { cond, target } if !frame[cond].truthy(heap)? => {
                pc = target;
                continue;
            }
            Instruction::JumpFalse { .. } => {}
            Instruction::JumpIfSet { param, target }
                if frame[param]
                    .small()
                    .is_none_or(|value| value.tag != abi::UNSET_TAG) =>
            {
                pc = target;
                continue;
            }
            Instruction::JumpIfSet { .. } => {}
            Instruction::Closure { function, dest } => {
                frame[dest] = ScalarValue::LocalFunction(function);
            }
            Instruction::Call { callee } => {
                // A visiting runtime must register suspended frame roots
                // before enabling nested calls.
                if visitor_active {
                    return None;
                }
                let ScalarValue::LocalFunction(function) = frame[callee] else {
                    return None;
                };
                let RawInstr::Call { args, .. } = &program.code[pc] else {
                    return None;
                };
                let args = args
                    .iter()
                    .map(|addr| frame.get(slot(*addr)?).cloned())
                    .collect::<Option<Vec<_>>>()?;
                retval = Some(
                    heap.with_roots(scalar_roots(&frame, retval.as_ref()), |heap| {
                        backend.call_values_at_depth(program, function, args, heap, depth + 1)
                    })?,
                );
            }
            Instruction::StringMethod { op, recv, arg } => {
                if backend.overridden_string_methods & op.mask() != 0 {
                    return None;
                }
                let recv = heap.string_object(frame[recv].small()?)?;
                let arg = match arg {
                    Some(index) => Some(heap.string(frame[index].small()?)?),
                    None => None,
                };
                retval = Some(op.evaluate(recv, arg)?);
            }
            Instruction::Struct { type_index, dest } => {
                let RawInstr::Struct { values, .. } = &program.code[pc] else {
                    return None;
                };
                let fields = values
                    .iter()
                    .map(|addr| frame[slot(*addr)?].small())
                    .collect::<Option<Vec<_>>>()?;
                let handle = heap.allocate_struct(
                    program,
                    type_index,
                    fields,
                    scalar_roots(&frame, retval.as_ref()),
                )?;
                frame[dest] = ScalarValue::Small(handle);
            }
            Instruction::Enum {
                type_index,
                variant,
                values,
                dest,
            } => {
                let fields = values
                    .iter()
                    .map(|index| frame[*index].small())
                    .collect::<Option<Vec<_>>>()?;
                let value = heap.allocate_enum(
                    program,
                    type_index,
                    variant,
                    fields,
                    scalar_roots(&frame, retval.as_ref()),
                )?;
                frame[dest] = ScalarValue::Small(value);
            }
            Instruction::MatchStruct {
                recv,
                type_index,
                dest,
            } => {
                let matched = frame[recv]
                    .small()
                    .and_then(|value| heap.matches_struct(program, value, type_index))?;
                frame[dest] = ScalarValue::boolean(matched);
            }
            Instruction::MatchEnum {
                recv,
                type_index,
                variant,
                dest,
            } => {
                let matched = frame[recv]
                    .small()
                    .and_then(|value| heap.matches_enum(program, value, type_index, variant))?;
                frame[dest] = ScalarValue::boolean(matched);
            }
            Instruction::MatchRange {
                value,
                lo,
                hi,
                inclusive,
                dest,
            } => {
                let lo = lo.map(|index| &frame[index]);
                let hi = hi.map(|index| &frame[index]);
                frame[dest] =
                    ScalarValue::boolean(matches_range(&frame[value], lo, hi, inclusive, heap));
            }
            Instruction::MatchType {
                recv,
                type_index,
                dest,
            } => {
                let matched = frame[recv]
                    .small()
                    .and_then(|value| heap.matches_type(program, value, type_index))?;
                frame[dest] = ScalarValue::boolean(matched);
            }
            Instruction::Vector { items, dest } => {
                let items = items.iter().map(|index| frame[*index].clone()).collect();
                let value = heap.allocate_vector(items, scalar_roots(&frame, retval.as_ref()))?;
                frame[dest] = ScalarValue::Small(value);
            }
            Instruction::Map { pairs, dest } => {
                let values = pairs
                    .iter()
                    .map(|index| frame[*index].clone())
                    .collect::<Vec<_>>();
                let pairs = values
                    .chunks_exact(2)
                    .map(|pair| (pair[0].clone(), pair[1].clone()))
                    .collect();
                let value = heap.allocate_map(pairs, scalar_roots(&frame, retval.as_ref()))?;
                frame[dest] = ScalarValue::Small(value);
            }
            Instruction::GetField { recv, name, dest } => {
                frame[dest] =
                    ScalarValue::Small(heap.get_field(program, frame[recv].small()?, name)?);
            }
            Instruction::SetField { recv, name, src } => {
                heap.set_field(program, frame[recv].small()?, name, frame[src].small()?)?;
            }
            Instruction::ReturnValue { dest } => frame[dest] = retval.as_ref()?.clone(),
            Instruction::Return { slot } => return Some(frame[slot].clone()),
        }
        pc += 1;
    }
}

#[cfg(feature = "jit")]
const INTRINSICS: &str = "\
declare {i64, i1} @llvm.sadd.with.overflow.i64(i64, i64)\n\
declare {i64, i1} @llvm.ssub.with.overflow.i64(i64, i64)\n\
declare {i64, i1} @llvm.smul.with.overflow.i64(i64, i64)\n";

#[cfg(feature = "jit")]
fn emit_ir(
    symbol: &str,
    entry: usize,
    slots: usize,
    region: BTreeMap<usize, Instruction>,
) -> String {
    let mut ir =
        format!("define i64 @{symbol}(ptr %frame, ptr %ctx, ptr %helper, ptr %poll) {{\nentry:\n");
    let frame_count = slots + 1;
    for slot in 0..frame_count {
        writeln!(
            ir,
            "  %s{slot} = getelementptr {{i64, i64}}, ptr %frame, i64 {slot}"
        )
        .unwrap();
    }
    writeln!(
        ir,
        "  %poll_enabled = icmp ne ptr %poll, null\n  br label %pc{entry}"
    )
    .unwrap();

    for (pc, instr) in region {
        let next = pc + 1;
        writeln!(ir, "pc{pc}:").unwrap();
        match instr {
            Instruction::Copy { src, dest } => {
                writeln!(ir, "  %v{pc} = load {{i64, i64}}, ptr %s{src}").unwrap();
                writeln!(
                    ir,
                    "  store {{i64, i64}} %v{pc}, ptr %s{dest}\n  br label %pc{next}"
                )
                .unwrap();
            }
            Instruction::Constant { value, dest } => {
                writeln!(
                    ir,
                    "  store {{i64, i64}} {{i64 {}, i64 {}}}, ptr %s{dest}\n  br label %pc{next}",
                    value.payload, value.tag,
                )
                .unwrap();
            }
            Instruction::DecimalConstant { .. } => {
                writeln!(ir, "  ret i64 {}", GUARD_EXIT | pc).unwrap();
            }
            Instruction::Enum { .. }
            | Instruction::MatchStruct { .. }
            | Instruction::MatchEnum { .. }
            | Instruction::MatchRange { .. }
            | Instruction::MatchType { .. }
            | Instruction::Vector { .. }
            | Instruction::Map { .. } => {
                writeln!(ir, "  ret i64 {}", GUARD_EXIT | pc).unwrap();
            }
            Instruction::StringConstant { index, dest } => {
                let operation = abi::LOAD_STRING;
                writeln!(ir, "  %loaded{pc} = call i8 %helper(ptr %ctx, ptr %frame, i64 {frame_count}, i64 {pc}, i64 {operation}, i64 {index}, i64 {dest}, i64 0)").unwrap();
                writeln!(ir, "  %ok{pc} = icmp ne i8 %loaded{pc}, 0\n  br i1 %ok{pc}, label %pc{next}, label %guard{pc}\nguard{pc}:\n  ret i64 {}", GUARD_EXIT | pc).unwrap();
            }
            Instruction::Not { src, dest } => {
                emit_truthiness(&mut ir, pc, src);

                writeln!(
                    ir,
                    "  %not{pc} = icmp eq i64 %v{pc}, 0\n  %bool{pc} = zext i1 %not{pc} to i64"
                )
                .unwrap();
                writeln!(
                    ir,
                    "  %pair{pc} = insertvalue {{i64, i64}} {{i64 0, i64 {}}}, i64 %bool{pc}, 0",
                    Scalar::BOOL_TAG,
                )
                .unwrap();
                writeln!(
                    ir,
                    "  store {{i64, i64}} %pair{pc}, ptr %s{dest}\n  br label %pc{next}"
                )
                .unwrap();
            }
            Instruction::Neg { src, dest } => {
                let number = Scalar::NUMBER_TAG;
                writeln!(ir,
                    "  %value{pc} = load {{i64, i64}}, ptr %s{src}\n  %tag{pc} = extractvalue {{i64, i64}} %value{pc}, 1\n  %is_number{pc} = icmp eq i64 %tag{pc}, {number}\n  br i1 %is_number{pc}, label %neg{pc}, label %guard{pc}\nguard{pc}:\n  ret i64 {}\nneg{pc}:\n  %payload{pc} = extractvalue {{i64, i64}} %value{pc}, 0\n  %checked{pc} = call {{i64, i1}} @llvm.ssub.with.overflow.i64(i64 0, i64 %payload{pc})\n  %overflow{pc} = extractvalue {{i64, i1}} %checked{pc}, 1\n  br i1 %overflow{pc}, label %guard{pc}, label %store{pc}\nstore{pc}:\n  %result{pc} = extractvalue {{i64, i1}} %checked{pc}, 0\n  %pair{pc} = insertvalue {{i64, i64}} {{i64 0, i64 {number}}}, i64 %result{pc}, 0\n  store {{i64, i64}} %pair{pc}, ptr %s{dest}\n  br label %pc{}", GUARD_EXIT | pc, pc + 1
                ).unwrap();
            }
            Instruction::Binary {
                op:
                    Binary::Div | Binary::Idiv | Binary::Mod | Binary::Pow | Binary::And | Binary::Or,
                ..
            } => {
                writeln!(ir, "  ret i64 {}", GUARD_EXIT | pc).unwrap();
            }
            Instruction::Binary { op, a, b, dest } => {
                let number = Scalar::NUMBER_TAG;
                writeln!(ir,
                    "  %a{pc} = load {{i64, i64}}, ptr %s{a}\n  %b{pc} = load {{i64, i64}}, ptr %s{b}\n  %at{pc} = extractvalue {{i64, i64}} %a{pc}, 1\n  %bt{pc} = extractvalue {{i64, i64}} %b{pc}, 1\n  %an{pc} = icmp eq i64 %at{pc}, {number}\n  %bn{pc} = icmp eq i64 %bt{pc}, {number}\n  %num{pc} = and i1 %an{pc}, %bn{pc}\n  br i1 %num{pc}, label %op{pc}, label %guard{pc}\nguard{pc}:\n  ret i64 {}\nop{pc}:\n  %av{pc} = extractvalue {{i64, i64}} %a{pc}, 0\n  %bv{pc} = extractvalue {{i64, i64}} %b{pc}, 0", GUARD_EXIT | pc
                ).unwrap();
                let (tag, op_name) = match op {
                    Binary::Add => (number, "sadd"),
                    Binary::Sub => (number, "ssub"),
                    Binary::Mul => (number, "smul"),
                    Binary::Div | Binary::Idiv | Binary::Mod | Binary::Pow => unreachable!(),
                    Binary::Eq => (Scalar::BOOL_TAG, "eq"),
                    Binary::Neq => (Scalar::BOOL_TAG, "ne"),
                    Binary::And | Binary::Or => unreachable!(),
                    Binary::Lt => (Scalar::BOOL_TAG, "slt"),
                    Binary::Le => (Scalar::BOOL_TAG, "sle"),
                    Binary::Gt => (Scalar::BOOL_TAG, "sgt"),
                    Binary::Ge => (Scalar::BOOL_TAG, "sge"),
                };
                if tag == number {
                    writeln!(ir, "  %checked{pc} = call {{i64, i1}} @llvm.{op_name}.with.overflow.i64(i64 %av{pc}, i64 %bv{pc})\n  %overflow{pc} = extractvalue {{i64, i1}} %checked{pc}, 1\n  br i1 %overflow{pc}, label %guard{pc}, label %store{pc}\nstore{pc}:\n  %r{pc} = extractvalue {{i64, i1}} %checked{pc}, 0").unwrap();
                } else {
                    writeln!(ir, "  %pred{pc} = icmp {op_name} i64 %av{pc}, %bv{pc}\n  %r{pc} = zext i1 %pred{pc} to i64").unwrap();
                }
                writeln!(ir, "  %result{pc} = insertvalue {{i64, i64}} {{i64 0, i64 {tag}}}, i64 %r{pc}, 0\n  store {{i64, i64}} %result{pc}, ptr %s{dest}\n  br label %pc{next}").unwrap();
            }
            Instruction::Jump { target } => {
                let edge = if target <= pc { "back" } else { "pc" };
                let label = if target <= pc { pc } else { target };
                writeln!(ir, "  br label %{edge}{label}").unwrap();
                emit_backedge(&mut ir, pc, target, frame_count);
            }
            Instruction::JumpFalse { cond, target } => {
                emit_truthiness(&mut ir, pc, cond);
                writeln!(ir, "  %cond{pc} = icmp ne i64 %v{pc}, 0").unwrap();
                let edge = if target <= pc { "back" } else { "pc" };
                let label = if target <= pc { pc } else { target };
                writeln!(
                    ir,
                    "  br i1 %cond{pc}, label %pc{next}, label %{edge}{label}"
                )
                .unwrap();
                emit_backedge(&mut ir, pc, target, frame_count);
            }
            Instruction::JumpIfSet { param, target } => {
                writeln!(ir, "  %set_value{pc} = load {{i64, i64}}, ptr %s{param}\n  %set_tag{pc} = extractvalue {{i64, i64}} %set_value{pc}, 1\n  %is_set{pc} = icmp ne i64 %set_tag{pc}, {}", abi::UNSET_TAG).unwrap();
                let target_edge = if target <= pc { "back" } else { "pc" };
                let target_label = if target <= pc { pc } else { target };
                writeln!(
                    ir,
                    "  br i1 %is_set{pc}, label %{target_edge}{target_label}, label %pc{next}"
                )
                .unwrap();
                emit_backedge(&mut ir, pc, target, frame_count);
            }
            Instruction::StringMethod { op, recv, arg } => {
                let operation = op.operation();
                let arg = arg.unwrap_or(slots);
                writeln!(ir, "  %called{pc} = call i8 %helper(ptr %ctx, ptr %frame, i64 {frame_count}, i64 {pc}, i64 {operation}, i64 {recv}, i64 {arg}, i64 {slots})").unwrap();
                writeln!(ir, "  %ok{pc} = icmp ne i8 %called{pc}, 0\n  br i1 %ok{pc}, label %pc{next}, label %guard{pc}\nguard{pc}:\n  ret i64 {}", GUARD_EXIT | pc).unwrap();
            }
            Instruction::ReturnValue { dest } => {
                writeln!(ir, "  %rv{pc} = load {{i64, i64}}, ptr %s{slots}\n  %rvt{pc} = extractvalue {{i64, i64}} %rv{pc}, 1\n  %rvset{pc} = icmp ne i64 %rvt{pc}, {}\n  br i1 %rvset{pc}, label %rvstore{pc}, label %guard{pc}\nguard{pc}:\n  ret i64 {}\nrvstore{pc}:\n  store {{i64, i64}} %rv{pc}, ptr %s{dest}\n  br label %pc{next}", abi::UNSET_TAG, GUARD_EXIT | pc).unwrap();
            }
            Instruction::Closure { .. }
            | Instruction::Call { .. }
            | Instruction::Struct { .. }
            | Instruction::GetField { .. }
            | Instruction::SetField { .. } => {
                writeln!(ir, "  ret i64 {}", GUARD_EXIT | pc).unwrap();
            }
            Instruction::Return { slot } => writeln!(ir, "  ret i64 {slot}").unwrap(),
        }
    }
    ir.push_str("}\n");
    ir
}

#[cfg(feature = "jit")]
fn emit_truthiness(ir: &mut String, pc: usize, slot: usize) {
    // Managed truthiness runs in the continuation. A handle index is not
    // a truth value and can change when a root visitor moves the object.
    writeln!(ir, "  %truth{pc} = load {{i64, i64}}, ptr %s{slot}\n  %tag{pc} = extractvalue {{i64, i64}} %truth{pc}, 1\n  %managed{pc} = icmp eq i64 %tag{pc}, {}\n  br i1 %managed{pc}, label %guard{pc}, label %scalar{pc}\nguard{pc}:\n  ret i64 {}\nscalar{pc}:\n  %v{pc} = extractvalue {{i64, i64}} %truth{pc}, 0",
        Scalar::HANDLE_TAG, GUARD_EXIT | pc).unwrap();
}

#[cfg(feature = "jit")]
fn emit_backedge(ir: &mut String, pc: usize, target: usize, slots: usize) {
    if target <= pc {
        // Publish the next PC and reload all frame values after a poll.
        // Leave polling disabled until the runtime registers a visitor.
        let operation = abi::POLL;
        writeln!(ir, "back{pc}:\n  br i1 %poll_enabled, label %safepoint{pc}, label %pc{target}\nsafepoint{pc}:\n  call i8 %poll(ptr %ctx, ptr %frame, i64 {slots}, i64 {target}, i64 {operation}, i64 0, i64 0, i64 0)\n  br label %pc{target}").unwrap();
    }
}

#[cfg(feature = "jit")]
pub(crate) fn emit_aot_ir(program: &Program, bytecode: &[u8]) -> (String, usize) {
    let mut ir = INTRINSICS.to_owned();
    writeln!(ir, "@mah_native_abi = constant i64 {}", abi::VERSION).unwrap();
    writeln!(ir, "@mah_bytecode_size = constant i64 {}", bytecode.len()).unwrap();
    write!(ir, "@mah_bytecode = constant [{} x i8] c\"", bytecode.len()).unwrap();
    for byte in bytecode {
        write!(ir, "\\{byte:02X}").unwrap();
    }
    ir.push_str("\"\n");
    let mut compiled = 0;
    for (index, function) in program.functions.iter().enumerate().skip(1) {
        if compiled == FUNCTION_LIMIT {
            break;
        }
        let (Ok(entry), Ok(slots)) = (
            usize::try_from(function.entry),
            usize::try_from(function.slot_count),
        ) else {
            continue;
        };
        if function.rest == 0
            && let Some(region) = region(program, entry, slots)
        {
            ir.push_str(&emit_ir(
                &format!("mah_function_{index}"),
                entry,
                slots,
                region,
            ));
            compiled += 1;
        }
    }
    (ir, compiled)
}

pub(crate) struct Backend {
    #[cfg(feature = "jit")]
    jit: OrcJit,
    #[cfg(feature = "aot-runner")]
    image: NativeImage,
    compiled: HashMap<usize, EntryPoint>,
    overridden_string_methods: u8,
    pub(crate) native_calls: usize,
    pub(crate) guard_exits: usize,
    pub(crate) compile_time: std::time::Duration,
}

impl Backend {
    pub(crate) fn new(program: &Program, _bytecode: &[u8]) -> Option<Self> {
        // Any user-installed method with this name can change unqualified
        // dispatch. Decline the shortcut even if its type is unrelated.
        let overridden_string_methods = program
            .code
            .iter()
            .filter_map(|instruction| {
                let RawInstr::Defmethod { name, .. } = instruction else {
                    return None;
                };
                StringMethod::decode(program.strings.get(*name)?)
            })
            .fold(0, |mask, method| mask | method.mask());
        Some(Self {
            #[cfg(feature = "jit")]
            jit: OrcJit::new()?,
            #[cfg(feature = "aot-runner")]
            image: NativeImage::load(_bytecode)?,
            compiled: HashMap::new(),
            overridden_string_methods,
            native_calls: 0,
            guard_exits: 0,
            compile_time: std::time::Duration::ZERO,
        })
    }

    #[cfg(feature = "jit")]
    fn compile(
        &mut self,
        program: &Program,
        index: usize,
        func: &FunctionDecl,
        slots: usize,
    ) -> Option<EntryPoint> {
        let entry = usize::try_from(func.entry).ok()?;
        let region = region(program, entry, slots)?;
        let symbol = format!("mah_function_{index}");
        let ir = format!("{INTRINSICS}{}", emit_ir(&symbol, entry, slots, region));
        let address = self.jit.compile(&ir, &CString::new(symbol).ok()?)?;

        // SAFETY: ORC compiled the verified definition with this exact C
        // signature. The address stays valid for the lifetime of self.jit.
        Some(unsafe { std::mem::transmute::<usize, EntryPoint>(address) })
    }

    pub(crate) fn call_values(
        &mut self,
        program: &Program,
        index: usize,
        frame: Vec<ScalarValue>,
        heap: &mut Heap,
    ) -> Option<ScalarValue> {
        self.call_values_at_depth(program, index, frame, heap, 0)
    }

    fn call_values_at_depth(
        &mut self,
        program: &Program,
        index: usize,
        mut frame: Vec<ScalarValue>,
        heap: &mut Heap,
        depth: usize,
    ) -> Option<ScalarValue> {
        if frame.iter().all(|value| value.small().is_some()) {
            return self.call_with_visitor(
                program,
                index,
                frame
                    .into_iter()
                    .map(|value| value.small())
                    .collect::<Option<Vec<_>>>()?,
                heap,
                None,
                depth,
            );
        }
        let func = program.functions.get(index)?;
        let entry = usize::try_from(func.entry).ok()?;
        let slots = usize::try_from(func.slot_count).ok()?;
        let param_count = usize::try_from(func.param_count).ok()?;
        let required = func
            .params
            .as_ref()
            .map(|params| {
                params
                    .iter()
                    .filter(|(_, has_default)| !has_default)
                    .count()
            })
            .unwrap_or(param_count);
        if depth >= 64
            || index == 0
            || func.rest != 0
            || frame.len() < required
            || frame.len() > param_count
            || slots > SLOT_LIMIT
        {
            return None;
        }
        frame.resize(
            param_count,
            ScalarValue::Small(Scalar {
                payload: 0,
                tag: abi::UNSET_TAG,
            }),
        );
        frame.resize(slots, ScalarValue::Small(Scalar::NONE));
        frame.push(ScalarValue::Small(Scalar {
            payload: 0,
            tag: abi::UNSET_TAG,
        }));
        resume(self, program, entry, frame, heap, depth, false)
    }

    fn call_with_visitor<'a>(
        &mut self,
        program: &'a Program,
        index: usize,
        mut frame: Vec<Scalar>,
        heap: &'a mut Heap,
        visitor: Option<&'a mut RootVisitor<'a>>,
        depth: usize,
    ) -> Option<ScalarValue> {
        let func = program.functions.get(index)?;
        let slots = usize::try_from(func.slot_count).ok()?;
        let param_count = usize::try_from(func.param_count).ok()?;
        let required = func
            .params
            .as_ref()
            .map(|params| {
                params
                    .iter()
                    .filter(|(_, has_default)| !has_default)
                    .count()
            })
            .unwrap_or(param_count);
        if depth >= 64
            || index == 0
            || func.rest != 0
            || frame.len() < required
            || frame.len() > param_count
            || frame.len() > slots
            || slots > SLOT_LIMIT
        {
            return None;
        }
        frame.resize(
            param_count,
            Scalar {
                payload: 0,
                tag: abi::UNSET_TAG,
            },
        );
        let entry = match self.compiled.get(&index) {
            Some(&entry) => entry,
            None => {
                if self.compiled.len() == FUNCTION_LIMIT {
                    return None;
                }
                #[cfg(feature = "jit")]
                let entry = {
                    let start = std::time::Instant::now();
                    let entry = self.compile(program, index, func, slots);
                    self.compile_time += start.elapsed();
                    entry?
                };
                #[cfg(feature = "aot-runner")]
                let entry = self
                    .image
                    .entry(&CString::new(format!("mah_function_{index}")).ok()?)?;
                self.compiled.insert(index, entry);
                entry
            }
        };
        frame.resize(slots, Scalar::NONE);
        frame.push(Scalar {
            payload: 0,
            tag: abi::UNSET_TAG,
        });

        let visitor_active = visitor.is_some();
        let poll = visitor_active.then_some(abi::helper as abi::Helper);
        let mut context = Context {
            program,
            heap,
            visitor,
            overridden_string_methods: self.overridden_string_methods,
        };
        // SAFETY: generated code only accesses initialized frame slots. The
        // context and helper pointers are valid for this synchronous call.
        let result = unsafe {
            entry(
                frame.as_mut_ptr(),
                std::ptr::from_mut(&mut context).cast(),
                abi::helper,
                poll,
            )
        };
        self.native_calls += 1;
        if result & GUARD_EXIT != 0 {
            self.guard_exits += 1;
            return resume(
                self,
                program,
                result & !GUARD_EXIT,
                frame.into_iter().map(ScalarValue::Small).collect(),
                context.heap,
                depth,
                visitor_active,
            );
        }
        Some(ScalarValue::Small(*frame.get(result)?))
    }

    pub(crate) fn compiled_count(&self) -> usize {
        self.compiled.len()
    }
}

#[cfg(all(test, feature = "jit"))]
mod tests {
    use super::*;
    use mah_vm::decode::Const;

    #[test]
    fn native_safepoints_publish_roots_and_reload_relocated_handles() {
        let function = |entry, slot_count, param_count| FunctionDecl {
            entry,
            slot_count,
            param_count,
            name: None,
            params: None,
            rest: 0,
        };
        let program = Program {
            strings: vec!["literal".into()],
            constants: vec![Const::Str(0), Const::False],
            types: vec![],
            natives: vec![],
            functions: vec![function(0, 0, 0), function(1, 4, 2)],
            code: vec![
                RawInstr::Halt,
                RawInstr::Move {
                    src: (0, 0),
                    dest: (0, 2),
                },
                RawInstr::Loadk { k: 0, dest: (0, 3) },
                RawInstr::Jmpf {
                    cond: (0, 1),
                    target: 6,
                },
                RawInstr::Loadk { k: 1, dest: (0, 1) },
                RawInstr::Jmp { target: 3 },
                RawInstr::Ret { value: (0, 2) },
            ],
            debug: None,
            handlers: vec![],
            minor: 0,
            tests: vec![],
            meta: None,
        };
        let mut backend = Backend::new(&program, &[]).unwrap();
        let mut heap = Heap::default();
        let old = heap.allocate_string("live argument", []).unwrap();
        let mut relocated: Option<Scalar> = None;
        let mut visits = Vec::new();
        let mut visit = |pc: usize, slot: &mut Scalar, heap: &mut Heap| {
            visits.push(pc);
            if pc == 3 && slot.payload == old.payload {
                let handle = *relocated.get_or_insert_with(|| heap.relocate_string(old));
                *slot = handle;
            }
        };
        let returned = backend
            .call_with_visitor(
                &program,
                1,
                vec![old, Scalar::boolean(true)],
                &mut heap,
                Some(&mut visit),
                0,
            )
            .unwrap()
            .small()
            .unwrap();
        assert_eq!(visits, [2, 2, 3, 3, 3]);
        assert_eq!(returned.payload, relocated.unwrap().payload);
        assert!(heap.string(old).is_none());
        assert_eq!(heap.string(returned), Some("live argument"));
        assert_eq!(backend.guard_exits, 0);
    }
}
