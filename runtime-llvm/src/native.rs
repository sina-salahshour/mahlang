//! Optional function-entry LLVM tier for bounded, scalar bytecode regions.

#[cfg(feature = "jit")]
use std::collections::BTreeMap;
use std::collections::HashMap;
use std::ffi::CString;
#[cfg(feature = "jit")]
use std::fmt::Write as _;

use mah_vm::decimal::Decimal;
use mah_vm::decode::FunctionDecl;
use mah_vm::decode::Program;
use mah_vm::decode::{Addr, BinOp, RawInstr};

use crate::abi::{self, CallFailure, Context, EntryPoint, RootVisitor, StringMethod};
#[cfg(feature = "aot-runner")]
use crate::aot::NativeImage;
use crate::call::Arguments;
use crate::frame::{Closure, Frame};
use crate::heap::Heap;
use crate::method::{self, MethodCall, Target};
#[cfg(feature = "jit")]
use crate::orc::OrcJit;
use crate::value::{Scalar, ScalarValue};
use crate::{Execution, RuntimeFault};

const SLOT_LIMIT: usize = 256;
#[cfg(feature = "jit")]
const INSTRUCTION_LIMIT: usize = 256;
const FUNCTION_LIMIT: usize = 64;

pub(crate) enum NativeFunction {
    Print,
    Write,
    Value(ValueNative),
}

impl NativeFunction {
    pub(crate) fn decode(program: &Program, index: usize) -> Option<Self> {
        let native = program.natives.get(index)?;
        let (function, arity) = match program.strings.get(native.name)?.as_str() {
            "io.print" => (Self::Print, 1),
            "io.write" => (Self::Write, 1),
            "value.type_name" => (Self::Value(ValueNative::TypeName), 1),
            "string.chars" => (Self::Value(ValueNative::StringChars), 1),
            "string.code_point" => (Self::Value(ValueNative::StringCodePoint), 1),
            "hooks.of" => (Self::Value(ValueNative::HooksOf), 1),
            "hooks.set_type" => (Self::Value(ValueNative::HooksSetType), 2),
            _ => return None,
        };
        (native.arity == arity).then_some(function)
    }
}

#[derive(Clone)]
pub(crate) enum NativeArgs<T> {
    One(T),
    Two(T, T),
}

impl NativeArgs<Addr> {
    pub(crate) fn decode(args: &[Addr]) -> Option<Self> {
        Some(match args {
            [one] => Self::One(*one),
            [one, two] => Self::Two(*one, *two),
            _ => return None,
        })
    }
}

impl<T> NativeArgs<T> {
    pub(crate) fn try_map<U>(self, mut read: impl FnMut(T) -> Option<U>) -> Option<NativeArgs<U>> {
        Some(match self {
            Self::One(arg) => NativeArgs::One(read(arg)?),
            Self::Two(first, second) => NativeArgs::Two(read(first)?, read(second)?),
        })
    }

    pub(crate) fn as_ref(&self) -> NativeArgs<&T> {
        match self {
            Self::One(arg) => NativeArgs::One(arg),
            Self::Two(first, second) => NativeArgs::Two(first, second),
        }
    }
}

#[derive(Clone, Copy)]
pub(crate) enum ValueNative {
    TypeName,
    StringChars,
    StringCodePoint,
    HooksOf,
    HooksSetType,
}

impl ValueNative {
    pub(crate) fn evaluate(
        self,
        program: &Program,
        heap: &mut Heap,
        args: NativeArgs<&ScalarValue>,
        roots: impl IntoIterator<Item = Scalar>,
        pc: usize,
    ) -> Execution<ScalarValue> {
        let value = match args {
            NativeArgs::One(value) => value,
            NativeArgs::Two(ty, hooks) if matches!(self, Self::HooksSetType) => {
                return heap.set_type_hooks(program, ty, hooks, pc);
            }
            NativeArgs::Two(..) => return None,
        };
        let result = match self {
            Self::HooksOf => return Some(Ok(heap.hooks_of(program, value))),
            Self::HooksSetType => return None,
            Self::TypeName => heap.allocate_type_name(program, value, roots)?,
            Self::StringChars | Self::StringCodePoint => {
                let split = matches!(self, Self::StringChars);
                let Some((handle, string)) = value
                    .small()
                    .and_then(|handle| Some((handle, heap.string_object(handle)?)))
                else {
                    let type_name = heap.dispatch_type(program, value)?;
                    let name = if split { "chars" } else { "code_point" };
                    return Some(Err(RuntimeFault {
                        pc,
                        message: format!("{name}: expected a String, got {type_name}"),
                    }));
                };
                if split {
                    heap.allocate_string_chars(handle, roots)?
                } else {
                    let mut chars = string.text.chars();
                    let (Some(ch), None) = (chars.next(), chars.next()) else {
                        return Some(Err(RuntimeFault {
                            pc,
                            message: format!(
                                "code_point: expected one character, got {}",
                                string.char_count()
                            ),
                        }));
                    };
                    Scalar {
                        payload: i64::from(u32::from(ch)),
                        tag: Scalar::NUMBER_TAG,
                    }
                }
            }
        };
        Some(Ok(ScalarValue::Small(result)))
    }
}

#[derive(Clone)]
enum Instruction<S> {
    Copy {
        src: S,
        dest: S,
    },
    Constant {
        value: Scalar,
        dest: S,
    },
    LoadType {
        value: Scalar,
        dest: S,
    },
    DecimalConstant {
        #[cfg_attr(not(feature = "jit"), allow(dead_code))]
        index: usize,
        value: Decimal,
        dest: S,
    },
    StringConstant {
        index: usize,
        dest: S,
    },
    Not {
        src: S,
        dest: S,
    },
    Neg {
        src: S,
        dest: S,
    },
    Binary {
        op: Binary,
        a: S,
        b: S,
        dest: S,
    },
    Jump {
        target: usize,
    },
    JumpFalse {
        cond: S,
        target: usize,
    },
    JumpIfSet {
        param: S,
        target: usize,
    },
    Closure {
        function: usize,
        dest: S,
    },
    Call,
    MethodCall,
    RegisterMethod,
    Spread {
        target: S,
        source: S,
        keyword: bool,
    },
    #[cfg_attr(not(feature = "jit"), allow(dead_code))]
    StringMethod {
        op: StringMethod,
        recv: S,
        arg: Option<S>,
    },
    ValueNative {
        op: ValueNative,
        args: NativeArgs<S>,
        dest: Option<S>,
    },
    Struct {
        type_index: usize,
        dest: S,
    },
    Enum {
        type_index: usize,
        variant: usize,
        values: Vec<S>,
        dest: S,
    },
    MatchStruct {
        recv: S,
        type_index: usize,
        dest: S,
    },
    MatchEnum {
        recv: S,
        type_index: usize,
        variant: usize,
        dest: S,
    },
    MatchFail,
    DeferAbove {
        depth: S,
        dest: S,
    },
    Throw {
        value: S,
    },
    MatchRange {
        value: S,
        lo: Option<S>,
        hi: Option<S>,
        inclusive: bool,
        dest: S,
    },
    MatchType {
        recv: S,
        type_index: usize,
        dest: S,
    },
    Vector {
        items: Vec<S>,
        dest: S,
    },
    Map {
        pairs: Vec<S>,
        dest: S,
    },
    GetField {
        recv: S,
        name: usize,
        dest: S,
    },
    SetField {
        recv: S,
        name: usize,
        src: S,
    },
    ReturnValue {
        dest: S,
    },
    Return {
        slot: S,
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
        program: &Program,
        a: &ScalarValue,
        b: &ScalarValue,
        heap: &mut Heap,
        roots: impl IntoIterator<Item = Scalar>,
        pc: usize,
    ) -> Execution<ScalarValue> {
        if matches!(self, Self::And | Self::Or) {
            let (a, b) = (a.truthy(heap)?, b.truthy(heap)?);
            return Some(Ok(ScalarValue::boolean(if matches!(self, Self::And) {
                a && b
            } else {
                a || b
            })));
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
                    _ => false,
                },
                _ => false,
            };
            return Some(Ok(ScalarValue::boolean(if matches!(self, Self::Eq) {
                equal
            } else {
                !equal
            })));
        }
        if matches!(self, Self::Lt | Self::Le | Self::Gt | Self::Ge) {
            let ordering = match (a.number(), b.number()) {
                (Some(a), Some(b)) => Some(a.cmp(&b)),
                _ => a
                    .small()
                    .and_then(|a| heap.string(a))
                    .zip(b.small().and_then(|b| heap.string(b)))
                    .map(|(a, b)| a.cmp(b)),
            };
            let Some(ordering) = ordering else {
                return Some(Err(self.type_fault(program, heap, a, b, pc)?));
            };
            use std::cmp::Ordering;
            return Some(Ok(ScalarValue::boolean(match self {
                Self::Lt => ordering == Ordering::Less,
                Self::Le => ordering != Ordering::Greater,
                Self::Gt => ordering == Ordering::Greater,
                Self::Ge => ordering != Ordering::Less,
                _ => unreachable!(),
            })));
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
                    return Some(Err(self.type_fault(program, heap, a, b, pc)?));
                }
                let count = usize::try_from(count.to_i64().unwrap_or(0).max(0)).ok()?;
                let capacity = text.len().checked_mul(count)?;
                let mut output = String::new();
                output.try_reserve_exact(capacity).ok()?;
                for _ in 0..count {
                    output.push_str(&text);
                }
                return Some(Ok(ScalarValue::Small(
                    heap.allocate_string(&output, roots)?,
                )));
            }
        }
        if matches!(self, Self::Add)
            && (a.small().and_then(|value| heap.string(value)).is_some()
                || b.small().and_then(|value| heap.string(value)).is_some())
        {
            let mut joined = String::new();
            heap.write_value(program, a, &mut joined)?;
            heap.write_value(program, b, &mut joined)?;
            return Some(Ok(ScalarValue::Small(
                heap.allocate_string(&joined, roots)?,
            )));
        }
        let (Some(a_num), Some(b_num)) = (a.number(), b.number()) else {
            return Some(Err(self.type_fault(program, heap, a, b, pc)?));
        };
        if matches!(self, Self::Pow) && let Some(message) = a_num.power_domain_error(&b_num) {
            return Some(Err(RuntimeFault { pc, message: message.to_owned() }));
        }
        if (matches!(self, Self::Div | Self::Idiv | Self::Mod) && b_num.is_zero())
            || (matches!(self, Self::Pow) && a_num.is_zero() && b_num.is_negative())
        {
            return Some(Err(RuntimeFault {
                pc,
                message: "Division by zero".to_owned(),
            }));
        }
        let value = match self {
            Self::Add => a_num.add(&b_num),
            Self::Sub => a_num.sub(&b_num),
            Self::Mul => a_num.mul(&b_num),
            Self::Div => a_num.div(&b_num),
            Self::Idiv => a_num.idiv(&b_num),
            Self::Mod => a_num.rem(&b_num),
            Self::Pow => a_num.pow(&b_num),
            Self::Eq | Self::Neq | Self::And | Self::Or => unreachable!(),
            Self::Lt | Self::Le | Self::Gt | Self::Ge => unreachable!(),
        };
        Some(
            value
                .map(ScalarValue::from_number)
                .map_err(|error| RuntimeFault {
                    pc,
                    message: error.mah_message().to_owned(),
                }),
        )
    }

    fn type_fault(
        self,
        program: &Program,
        heap: &Heap,
        left: &ScalarValue,
        right: &ScalarValue,
        pc: usize,
    ) -> Option<RuntimeFault> {
        let left = heap.dispatch_type(program, left)?;
        let right = heap.dispatch_type(program, right)?;
        let symbol = match self {
            Self::Add => "+",
            Self::Sub => "-",
            Self::Mul => "*",
            Self::Div => "/",
            Self::Idiv => "//",
            Self::Mod => "%",
            Self::Pow => "**",
            Self::Lt => "<",
            Self::Le => "<=",
            Self::Gt => ">",
            Self::Ge => ">=",
            Self::Eq | Self::Neq | Self::And | Self::Or => unreachable!(),
        };
        let message = if matches!(self, Self::Lt | Self::Le | Self::Gt | Self::Ge) {
            format!("Cannot compare {left} and {right} with '{symbol}'")
        } else {
            format!("Cannot apply '{symbol}' to {left} and {right}")
        };
        Some(RuntimeFault { pc, message })
    }
}

pub(crate) fn negate(
    program: &Program,
    heap: &Heap,
    value: &ScalarValue,
    pc: usize,
) -> Execution<ScalarValue> {
    let Some(number) = value.number() else {
        let type_name = heap.dispatch_type(program, value)?;
        return Some(Err(RuntimeFault {
            pc,
            message: format!("Cannot negate {type_name}"),
        }));
    };
    Some(
        number
            .neg()
            .map(ScalarValue::from_number)
            .map_err(|error| RuntimeFault {
                pc,
                message: error.mah_message().to_owned(),
            }),
    )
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
fn region(
    program: &Program,
    entry: usize,
    slots: usize,
) -> Option<BTreeMap<usize, (Instruction<usize>, bool)>> {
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
        if instructions.len() == INSTRUCTION_LIMIT {
            return None;
        }
        let mut captured = false;
        let decoded = decode_instruction(program, pc, |address| {
            if address.0 == 0 {
                slot(address)
            } else {
                captured = true;
                Some(0)
            }
        })?;
        match decoded {
            Instruction::Return { .. }
            | Instruction::MatchFail
            | Instruction::DeferAbove { .. }
            | Instruction::Throw { .. } => {}
            Instruction::Jump { target } => pending.push(target),
            Instruction::JumpFalse { target, .. } | Instruction::JumpIfSet { target, .. } => {
                pending.push(target);
                pending.push(pc + 1);
            }
            _ => pending.push(pc + 1),
        }
        instructions.insert(pc, (decoded, captured));
    }
    Some(instructions)
}

fn decode_instruction<S>(
    program: &Program,
    pc: usize,
    mut slot: impl FnMut(Addr) -> Option<S>,
) -> Option<Instruction<S>> {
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
                    ScalarValue::Decimal(value) => Instruction::DecimalConstant {
                        index: *k,
                        value,
                        dest,
                    },
                },
            }
        }
        RawInstr::LoadType { kind, index, dest } => Instruction::LoadType {
            value: Scalar::type_value(*kind, *index)?,
            dest: slot(*dest)?,
        },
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
        RawInstr::Call { .. } | RawInstr::CallKw { .. } | RawInstr::CallSpread { .. } => {
            Instruction::Call
        }
        RawInstr::Spread {
            target,
            source,
            keyword,
        } => Instruction::Spread {
            target: slot(*target)?,
            source: slot(*source)?,
            keyword: *keyword,
        },
        RawInstr::CallMethod {
            recv,
            name,
            args,
            trait_: None,
        } => {
            let string_method = StringMethod::decode(program.strings.get(*name)?);
            match (string_method, args.as_slice()) {
                (Some(op @ StringMethod::Len), []) => Instruction::StringMethod {
                    op,
                    recv: slot(*recv)?,
                    arg: None,
                },
                (Some(op), [arg]) if !matches!(op, StringMethod::Len) => {
                    Instruction::StringMethod {
                        op,
                        recv: slot(*recv)?,
                        arg: Some(slot(*arg)?),
                    }
                }
                _ => Instruction::MethodCall,
            }
        }
        RawInstr::CallMethod { .. }
        | RawInstr::CallMethodKw { .. }
        | RawInstr::CallMethodSpread { .. } => Instruction::MethodCall,
        RawInstr::Defmethod { .. } => Instruction::RegisterMethod,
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
        RawInstr::MatchFail => Instruction::MatchFail,
        // Defer-stack mutations request fallback, so the local depth is zero.
        RawInstr::DeferDepth { dest } => Instruction::Constant {
            value: Scalar::ZERO,
            dest: slot(*dest)?,
        },
        RawInstr::DeferAbove { depth, dest } => Instruction::DeferAbove {
            depth: slot(*depth)?,
            dest: slot(*dest)?,
        },
        RawInstr::Throw { value } => Instruction::Throw {
            value: slot(*value)?,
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
        RawInstr::Native { native, args, dest } => {
            let NativeFunction::Value(op) = NativeFunction::decode(program, *native)? else {
                return None;
            };
            Instruction::ValueNative {
                op,
                args: NativeArgs::decode(args)?.try_map(&mut slot)?,
                dest: match dest {
                    Some(dest) => Some(slot(*dest)?),
                    None => None,
                },
            }
        }
        _ => return None,
    })
}

fn resume(
    backend: &mut Backend,
    program: &Program,
    mut pc: usize,
    mut frame: Frame,
    mut retval: Option<ScalarValue>,
    heap: &mut Heap,
    depth: usize,
    visitor_active: bool,
) -> Execution<ScalarValue> {
    macro_rules! read {
        ($slot:expr) => {
            frame.read(heap, $slot)?
        };
    }
    macro_rules! write {
        ($slot:expr, $value:expr) => {{
            let value = $value;
            frame.write(heap, $slot, value)?;
        }};
    }
    loop {
        match decode_instruction(program, pc, Some)? {
            Instruction::Copy { src, dest } => write!(dest, read!(src)),
            Instruction::Constant { value, dest } | Instruction::LoadType { value, dest } => {
                write!(dest, ScalarValue::Small(value));
            }
            Instruction::DecimalConstant { value, dest, .. } => {
                write!(dest, ScalarValue::Decimal(value))
            }
            Instruction::StringConstant { index, dest } => {
                let value = heap
                    .allocate_string(program.strings.get(index)?, frame.roots(retval.as_ref()))?;
                write!(dest, ScalarValue::Small(value));
            }
            Instruction::Not { src, dest } => {
                write!(dest, ScalarValue::boolean(!read!(src).truthy(heap)?));
            }
            Instruction::Neg { src, dest } => match negate(program, heap, &read!(src), pc)? {
                Ok(value) => write!(dest, value),
                Err(fault) => return Some(Err(fault)),
            },
            Instruction::Binary { op, a, b, dest } => {
                let (left, right) = (read!(a), read!(b));
                match op.evaluate(
                    program,
                    &left,
                    &right,
                    heap,
                    frame.roots(retval.as_ref()),
                    pc,
                )? {
                    Ok(value) => write!(dest, value),
                    Err(fault) => return Some(Err(fault)),
                }
            }
            Instruction::Jump { target } => {
                pc = target;
                continue;
            }
            Instruction::JumpFalse { cond, target } if !read!(cond).truthy(heap)? => {
                pc = target;
                continue;
            }
            Instruction::JumpFalse { .. } => {}
            Instruction::JumpIfSet { param, target }
                if read!(param)
                    .small()
                    .is_none_or(|value| value.tag != abi::UNSET_TAG) =>
            {
                pc = target;
                continue;
            }
            Instruction::JumpIfSet { .. } => {}
            Instruction::Closure { function, dest } => {
                write!(dest, frame.closure(heap, function, retval.as_ref())?);
            }
            Instruction::Call => {
                // A moving visitor needs to update roots in suspended
                // frames before it can participate in nested calls.
                if visitor_active {
                    return None;
                }
                let (callee, args) = Arguments::read(program, &program.code[pc], heap, |addr| {
                    frame.read(heap, addr)
                })?;
                let closure = heap.closure(callee.small()?)?;
                let result = frame.with_suspended(heap, retval.as_ref(), |heap| {
                    backend.call_values_at_depth(program, closure, args, heap, depth + 1)
                })?;
                retval = Some(match result {
                    Ok(value) => value,
                    Err(fault) => return Some(Err(fault)),
                });
            }
            Instruction::Spread {
                target,
                source,
                keyword,
            } => {
                heap.spread(read!(target).small()?, read!(source).small()?, keyword)?;
            }
            Instruction::StringMethod { .. } | Instruction::MethodCall => {
                let call = MethodCall::read(program, &program.code[pc], heap, |addr| {
                    frame.read(heap, addr)
                })?;
                retval = Some(match heap.methods.resolve(program, heap, &call)? {
                    Target::Native(qualifier) => match method::call_native(
                        program,
                        heap,
                        call,
                        qualifier,
                        pc,
                        frame.roots(retval.as_ref()),
                    )? {
                        Ok(value) => value,
                        Err(fault) => return Some(Err(fault)),
                    },
                    Target::Registered(closure, include_receiver) => {
                        if visitor_active {
                            return None;
                        }
                        let args = if include_receiver {
                            call.args.with_receiver(call.recv)
                        } else {
                            call.args
                        };
                        match frame.with_suspended(heap, retval.as_ref(), |heap| {
                            backend.call_values_at_depth(program, closure, args, heap, depth + 1)
                        })? {
                            Ok(value) => value,
                            Err(fault) => return Some(Err(fault)),
                        }
                    }
                });
            }
            Instruction::RegisterMethod => {
                let instruction = &program.code[pc];
                let RawInstr::Defmethod { closure, .. } = instruction else {
                    return None;
                };
                let closure = heap.closure(read!(*closure).small()?)?;
                heap.methods.register(program, instruction, closure)?;
            }
            Instruction::Struct { type_index, dest } => {
                let RawInstr::Struct { values, .. } = &program.code[pc] else {
                    return None;
                };
                let fields = values
                    .iter()
                    .map(|&addr| frame.read(heap, addr))
                    .collect::<Option<Vec<_>>>()?;
                let handle = heap.allocate_struct(
                    program,
                    type_index,
                    fields,
                    frame.roots(retval.as_ref()),
                )?;
                write!(dest, ScalarValue::Small(handle));
            }
            Instruction::Enum {
                type_index,
                variant,
                values,
                dest,
            } => {
                let fields = values
                    .into_iter()
                    .map(|addr| frame.read(heap, addr))
                    .collect::<Option<Vec<_>>>()?;
                let value = heap.allocate_enum(
                    program,
                    type_index,
                    variant,
                    fields,
                    frame.roots(retval.as_ref()),
                )?;
                write!(dest, ScalarValue::Small(value));
            }
            Instruction::MatchStruct {
                recv,
                type_index,
                dest,
            } => {
                let matched = heap.matches_struct(program, &read!(recv), type_index)?;
                write!(dest, ScalarValue::boolean(matched));
            }
            Instruction::MatchEnum {
                recv,
                type_index,
                variant,
                dest,
            } => {
                let matched = heap.matches_enum(program, &read!(recv), type_index, variant)?;
                write!(dest, ScalarValue::boolean(matched));
            }
            Instruction::MatchFail => return Some(Err(RuntimeFault::match_failed(pc))),
            Instruction::DeferAbove { depth, dest } => {
                let above = read!(depth).number()? < Decimal::from_i64(0);
                write!(dest, ScalarValue::boolean(above));
            }
            Instruction::Throw { value } => {
                let value = read!(value);
                pc = frame.catch_throw(program, heap, pc, value)?;
                continue;
            }
            Instruction::MatchRange {
                value,
                lo,
                hi,
                inclusive,
                dest,
            } => {
                let lo = match lo {
                    Some(addr) => Some(read!(addr)),
                    None => None,
                };
                let hi = match hi {
                    Some(addr) => Some(read!(addr)),
                    None => None,
                };
                write!(
                    dest,
                    ScalarValue::boolean(matches_range(
                        &read!(value),
                        lo.as_ref(),
                        hi.as_ref(),
                        inclusive,
                        heap
                    ))
                );
            }
            Instruction::MatchType {
                recv,
                type_index,
                dest,
            } => {
                let matched = heap.matches_type(program, &read!(recv), type_index)?;
                write!(dest, ScalarValue::boolean(matched));
            }
            Instruction::Vector { items, dest } => {
                let items = items
                    .into_iter()
                    .map(|addr| frame.read(heap, addr))
                    .collect::<Option<_>>()?;
                let value = heap.allocate_vector(items, frame.roots(retval.as_ref()))?;
                write!(dest, ScalarValue::Small(value));
            }
            Instruction::Map { pairs, dest } => {
                let pairs = pairs
                    .chunks_exact(2)
                    .map(|pair| Some((frame.read(heap, pair[0])?, frame.read(heap, pair[1])?)))
                    .collect::<Option<_>>()?;
                let value = match heap.allocate_map(pairs, frame.roots(retval.as_ref()))? {
                    Ok(value) => value,
                    Err(key) => return Some(Err(heap.map_key_fault(program, &key, pc)?)),
                };
                write!(dest, ScalarValue::Small(value));
            }
            Instruction::GetField { recv, name, dest } => {
                let recv = read!(recv);
                let Some(value) = recv
                    .small()
                    .and_then(|recv| heap.get_field(program, recv, name))
                else {
                    return Some(Err(heap.field_fault(program, &recv, name, pc)?));
                };
                write!(dest, value);
            }
            Instruction::SetField { recv, name, src } => {
                let recv = read!(recv);
                let value = read!(src);
                if recv
                    .small()
                    .and_then(|recv| heap.set_field(program, recv, name, value))
                    .is_none()
                {
                    return Some(Err(heap.field_fault(program, &recv, name, pc)?));
                }
            }
            Instruction::ReturnValue { dest } => write!(dest, retval.as_ref()?.clone()),
            Instruction::ValueNative { op, args, dest } => {
                let args = args.try_map(|addr| frame.read(heap, addr))?;
                let value = match op.evaluate(
                    program,
                    heap,
                    args.as_ref(),
                    frame.roots(retval.as_ref()),
                    pc,
                )? {
                    Ok(value) => value,
                    Err(fault) => return Some(Err(fault)),
                };
                if let Some(dest) = dest {
                    write!(dest, value);
                } else {
                    retval = Some(value);
                }
            }
            Instruction::Return { slot } => {
                let value = read!(slot);
                frame.finish(heap)?;
                return Some(Ok(value));
            }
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
    region: BTreeMap<usize, (Instruction<usize>, bool)>,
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

    for (pc, (instr, captured)) in region {
        let next = pc + 1;
        writeln!(ir, "pc{pc}:").unwrap();
        if captured {
            match instr {
                Instruction::Copy { .. } | Instruction::LoadType { .. } => {
                    emit_instruction_helper(&mut ir, pc, frame_count, abi::COPY_CAPTURED, 0);
                }
                Instruction::Closure { .. } => {
                    emit_instruction_helper(&mut ir, pc, frame_count, abi::MAKE_CLOSURE, 0);
                }
                Instruction::Binary { .. } => {
                    emit_instruction_helper(&mut ir, pc, frame_count, abi::BINARY, 0);
                }
                Instruction::Neg { .. } => {
                    emit_instruction_helper(&mut ir, pc, frame_count, abi::NEGATE, 0);
                }
                Instruction::GetField { .. }
                | Instruction::SetField { .. }
                | Instruction::MatchStruct { .. }
                | Instruction::MatchEnum { .. } => {
                    emit_instruction_helper(&mut ir, pc, frame_count, abi::RECORD, 0);
                }
                Instruction::MatchRange { .. } | Instruction::MatchType { .. } => {
                    emit_instruction_helper(&mut ir, pc, frame_count, abi::MATCH_VALUE, 0);
                }
                Instruction::StringMethod { .. } => {
                    emit_instruction_helper(&mut ir, pc, frame_count, abi::CALL_METHOD, slots);
                }
                Instruction::ValueNative { .. } => {
                    emit_instruction_helper(&mut ir, pc, frame_count, abi::VALUE_NATIVE, slots);
                }
                Instruction::Struct { .. }
                | Instruction::Enum { .. }
                | Instruction::Vector { .. }
                | Instruction::Map { .. } => {
                    emit_instruction_helper(&mut ir, pc, frame_count, abi::ALLOCATE_AGGREGATE, 0);
                }
                Instruction::Return { .. } => {
                    let operation = abi::COPY_CAPTURED;
                    writeln!(ir, "  %read{pc} = call i8 %helper(ptr %ctx, ptr %frame, i64 {frame_count}, i64 {pc}, i64 {operation}, i64 0, i64 0, i64 {slots})").unwrap();
                    writeln!(ir, "  %ok{pc} = icmp ne i8 %read{pc}, 0\n  %return{pc} = select i1 %ok{pc}, i64 {slots}, i64 {}\n  ret i64 %return{pc}", GUARD_EXIT | pc).unwrap();
                }
                _ => writeln!(ir, "  ret i64 {}", GUARD_EXIT | pc).unwrap(),
            }
            continue;
        }
        match instr {
            Instruction::Copy { src, dest } => {
                writeln!(ir, "  %v{pc} = load {{i64, i64}}, ptr %s{src}").unwrap();
                writeln!(
                    ir,
                    "  store {{i64, i64}} %v{pc}, ptr %s{dest}\n  br label %pc{next}"
                )
                .unwrap();
            }
            Instruction::Constant { value, dest } | Instruction::LoadType { value, dest } => {
                writeln!(
                    ir,
                    "  store {{i64, i64}} {{i64 {}, i64 {}}}, ptr %s{dest}\n  br label %pc{next}",
                    value.payload, value.tag,
                )
                .unwrap();
            }
            Instruction::MatchFail => {
                writeln!(ir, "  ret i64 {}", GUARD_EXIT | pc).unwrap();
            }
            Instruction::StringConstant { index, dest }
            | Instruction::DecimalConstant { index, dest, .. } => {
                let operation = if matches!(instr, Instruction::StringConstant { .. }) {
                    abi::LOAD_STRING
                } else {
                    abi::LOAD_DECIMAL
                };
                writeln!(ir, "  %loaded{pc} = call i8 %helper(ptr %ctx, ptr %frame, i64 {frame_count}, i64 {pc}, i64 {operation}, i64 {index}, i64 {dest}, i64 0)").unwrap();
                writeln!(ir, "  %ok{pc} = icmp ne i8 %loaded{pc}, 0\n  br i1 %ok{pc}, label %pc{next}, label %guard{pc}\nguard{pc}:\n  ret i64 {}", GUARD_EXIT | pc).unwrap();
            }
            Instruction::GetField { .. }
            | Instruction::SetField { .. }
            | Instruction::MatchStruct { .. }
            | Instruction::MatchEnum { .. } => {
                emit_instruction_helper(&mut ir, pc, frame_count, abi::RECORD, 0);
            }
            Instruction::MatchRange { .. } | Instruction::MatchType { .. } => {
                emit_instruction_helper(&mut ir, pc, frame_count, abi::MATCH_VALUE, 0);
            }
            Instruction::Struct { .. }
            | Instruction::Enum { .. }
            | Instruction::Vector { .. }
            | Instruction::Map { .. } => {
                emit_instruction_helper(&mut ir, pc, frame_count, abi::ALLOCATE_AGGREGATE, 0);
            }
            Instruction::Not { src, dest } => {
                emit_truthiness(&mut ir, pc, src, frame_count);

                writeln!(
                    ir,
                    "  %not{pc} = xor i1 %truth_value{pc}, true\n  %bool{pc} = zext i1 %not{pc} to i64"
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
                    "  %value{pc} = load {{i64, i64}}, ptr %s{src}\n  %tag{pc} = extractvalue {{i64, i64}} %value{pc}, 1\n  %is_number{pc} = icmp eq i64 %tag{pc}, {number}\n  br i1 %is_number{pc}, label %neg{pc}, label %guard{pc}\nneg{pc}:\n  %payload{pc} = extractvalue {{i64, i64}} %value{pc}, 0\n  %checked{pc} = call {{i64, i1}} @llvm.ssub.with.overflow.i64(i64 0, i64 %payload{pc})\n  %overflow{pc} = extractvalue {{i64, i1}} %checked{pc}, 1\n  br i1 %overflow{pc}, label %guard{pc}, label %store{pc}\nstore{pc}:\n  %result{pc} = extractvalue {{i64, i1}} %checked{pc}, 0\n  %pair{pc} = insertvalue {{i64, i64}} {{i64 0, i64 {number}}}, i64 %result{pc}, 0\n  store {{i64, i64}} %pair{pc}, ptr %s{dest}\n  br label %pc{}", pc + 1
                ).unwrap();
                writeln!(ir, "guard{pc}:").unwrap();
                emit_instruction_helper(&mut ir, pc, frame_count, abi::NEGATE, 0);
            }
            Instruction::Binary {
                op:
                    Binary::Div | Binary::Idiv | Binary::Mod | Binary::Pow | Binary::And | Binary::Or,
                ..
            } => {
                emit_instruction_helper(&mut ir, pc, frame_count, abi::BINARY, 0);
            }
            Instruction::Binary { op, a, b, dest } => {
                let number = Scalar::NUMBER_TAG;
                writeln!(ir,
                    "  %a{pc} = load {{i64, i64}}, ptr %s{a}\n  %b{pc} = load {{i64, i64}}, ptr %s{b}\n  %at{pc} = extractvalue {{i64, i64}} %a{pc}, 1\n  %bt{pc} = extractvalue {{i64, i64}} %b{pc}, 1\n  %an{pc} = icmp eq i64 %at{pc}, {number}\n  %bn{pc} = icmp eq i64 %bt{pc}, {number}\n  %num{pc} = and i1 %an{pc}, %bn{pc}\n  br i1 %num{pc}, label %op{pc}, label %guard{pc}\nop{pc}:\n  %av{pc} = extractvalue {{i64, i64}} %a{pc}, 0\n  %bv{pc} = extractvalue {{i64, i64}} %b{pc}, 0"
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
                writeln!(ir, "guard{pc}:").unwrap();
                emit_instruction_helper(&mut ir, pc, frame_count, abi::BINARY, 0);
            }
            Instruction::Jump { target } => {
                let edge = if target <= pc { "back" } else { "pc" };
                let label = if target <= pc { pc } else { target };
                writeln!(ir, "  br label %{edge}{label}").unwrap();
                emit_backedge(&mut ir, pc, target, frame_count);
            }
            Instruction::JumpFalse { cond, target } => {
                emit_truthiness(&mut ir, pc, cond, frame_count);
                let edge = if target <= pc { "back" } else { "pc" };
                let label = if target <= pc { pc } else { target };
                writeln!(
                    ir,
                    "  br i1 %truth_value{pc}, label %pc{next}, label %{edge}{label}"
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
            Instruction::MethodCall => {
                emit_instruction_helper(&mut ir, pc, frame_count, abi::CALL_METHOD, slots);
            }
            Instruction::ValueNative { .. } => {
                emit_instruction_helper(&mut ir, pc, frame_count, abi::VALUE_NATIVE, slots);
            }
            Instruction::Call => {
                emit_instruction_helper(&mut ir, pc, frame_count, abi::CALL, slots);
            }
            Instruction::Closure { .. } => {
                emit_instruction_helper(&mut ir, pc, frame_count, abi::MAKE_CLOSURE, 0);
            }
            Instruction::ReturnValue { dest } => {
                writeln!(ir, "  %rv{pc} = load {{i64, i64}}, ptr %s{slots}\n  %rvt{pc} = extractvalue {{i64, i64}} %rv{pc}, 1\n  %rvset{pc} = icmp ne i64 %rvt{pc}, {}\n  br i1 %rvset{pc}, label %rvstore{pc}, label %guard{pc}\nguard{pc}:\n  ret i64 {}\nrvstore{pc}:\n  store {{i64, i64}} %rv{pc}, ptr %s{dest}\n  br label %pc{next}", abi::UNSET_TAG, GUARD_EXIT | pc).unwrap();
            }
            Instruction::DeferAbove { .. }
            | Instruction::Throw { .. }
            | Instruction::RegisterMethod
            | Instruction::Spread { .. } => {
                writeln!(ir, "  ret i64 {}", GUARD_EXIT | pc).unwrap();
            }
            Instruction::Return { slot } => writeln!(ir, "  ret i64 {slot}").unwrap(),
        }
    }
    ir.push_str("}\n");
    ir
}

#[cfg(feature = "jit")]
fn emit_instruction_helper(
    ir: &mut String,
    pc: usize,
    frame_count: usize,
    operation: usize,
    dest: usize,
) {
    writeln!(ir, "  %handled{pc} = call i8 %helper(ptr %ctx, ptr %frame, i64 {frame_count}, i64 {pc}, i64 {operation}, i64 0, i64 0, i64 {dest})").unwrap();
    writeln!(ir, "  %helper_ok{pc} = icmp ne i8 %handled{pc}, 0\n  br i1 %helper_ok{pc}, label %pc{}, label %unsupported{pc}\nunsupported{pc}:\n  ret i64 {}", pc + 1, GUARD_EXIT | pc).unwrap();
}

#[cfg(feature = "jit")]
fn emit_truthiness(ir: &mut String, pc: usize, slot: usize, frame_count: usize) {
    let handle = Scalar::HANDLE_TAG;
    let operation = abi::TRUTHINESS;
    let truth_true = abi::TRUTH_TRUE;
    writeln!(ir, "  %truth{pc} = load {{i64, i64}}, ptr %s{slot}
  %tag{pc} = extractvalue {{i64, i64}} %truth{pc}, 1
  %is_managed{pc} = icmp eq i64 %tag{pc}, {handle}
  br i1 %is_managed{pc}, label %managed{pc}, label %scalar{pc}
managed{pc}:
  %status{pc} = call i8 %helper(ptr %ctx, ptr %frame, i64 {frame_count}, i64 {pc}, i64 {operation}, i64 {slot}, i64 0, i64 0)
  %supported{pc} = icmp ne i8 %status{pc}, 0
  br i1 %supported{pc}, label %managed_truth{pc}, label %guard{pc}
guard{pc}:
  ret i64 {}
managed_truth{pc}:
  %test_managed{pc} = icmp eq i8 %status{pc}, {truth_true}
  br label %truth_ready{pc}
scalar{pc}:
  %payload{pc} = extractvalue {{i64, i64}} %truth{pc}, 0
  %test_scalar{pc} = icmp ne i64 %payload{pc}, 0
  br label %truth_ready{pc}
truth_ready{pc}:
  %truth_value{pc} = phi i1 [ %test_managed{pc}, %managed_truth{pc} ], [ %test_scalar{pc}, %scalar{pc} ]",
        GUARD_EXIT | pc).unwrap();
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
        if let Some(region) = region(program, entry, slots) {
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
        closure: Closure,
        args: Arguments,
        heap: &mut Heap,
    ) -> Execution<ScalarValue> {
        self.call_values_at_depth(program, closure, args, heap, 0)
    }

    pub(crate) fn call_values_at_depth(
        &mut self,
        program: &Program,
        closure: Closure,
        args: Arguments,
        heap: &mut Heap,
        depth: usize,
    ) -> Execution<ScalarValue> {
        let index = closure.function;
        let func = program.functions.get(index)?;
        Self::validated_frame_slots(func, index, depth)?;
        let frame = args.bind(program, func, heap)?;
        let slots = if frame.iter().all(|value| value.small().is_some()) {
            frame
                .iter()
                .map(ScalarValue::small)
                .collect::<Option<Vec<_>>>()?
        } else {
            let mut roots = frame
                .iter()
                .filter_map(ScalarValue::small)
                .collect::<Vec<_>>();
            let mut slots = Vec::with_capacity(frame.len());
            for value in frame {
                let slot = match value {
                    ScalarValue::Small(value) => value,
                    ScalarValue::Decimal(value) => {
                        let value = heap.allocate_decimal(value, roots.iter().copied())?;
                        roots.push(value);
                        value
                    }
                };
                slots.push(slot);
            }
            slots
        };
        self.call_with_visitor(program, closure, slots, heap, None, depth)
    }

    fn call_with_visitor<'a>(
        &mut self,
        program: &'a Program,
        closure: Closure,
        mut frame: Vec<Scalar>,
        heap: &'a mut Heap,
        visitor: Option<&'a mut RootVisitor<'a>>,
        depth: usize,
    ) -> Execution<ScalarValue> {
        let index = closure.function;
        let func = program.functions.get(index)?;
        let slots = Self::validated_frame_slots(func, index, depth)?;
        if frame.len() != usize::try_from(func.param_count).ok()? {
            return None;
        }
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
        frame.push(Scalar::UNSET);

        let visitor_active = visitor.is_some();
        let poll = visitor_active.then_some(abi::helper as abi::Helper);
        let overridden_string_methods = self.overridden_string_methods;
        let mut context = Context {
            program,
            heap,
            backend: self,
            depth,
            parent: closure.parent,
            captured: None,
            visitor,
            overridden_string_methods,
            call_failure: None,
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
        if result & GUARD_EXIT == 0 && context.call_failure.is_none() {
            context.publish_frame(&frame)?;
        }
        let Context {
            heap,
            parent,
            captured,
            call_failure,
            ..
        } = context;
        self.native_calls += 1;
        if let Some(failure) = call_failure {
            return match failure {
                CallFailure::Unsupported => None,
                CallFailure::Fault(fault) => Some(Err(fault)),
            };
        }
        if result & GUARD_EXIT != 0 {
            self.guard_exits += 1;
            let retval = frame
                .pop()
                .filter(|value| value.tag != abi::UNSET_TAG)
                .map(|value| ScalarValue::from_native(value, heap));
            let slots = frame
                .into_iter()
                .map(|value| ScalarValue::from_native(value, heap))
                .collect();
            return resume(
                self,
                program,
                result & !GUARD_EXIT,
                Frame::with_capture(slots, parent, captured),
                retval,
                heap,
                depth,
                visitor_active,
            );
        }
        Some(Ok(ScalarValue::from_native(*frame.get(result)?, heap)))
    }

    fn validated_frame_slots(func: &FunctionDecl, index: usize, depth: usize) -> Option<usize> {
        let slots = usize::try_from(func.slot_count).ok()?;
        (index != 0 && depth < 64 && slots <= SLOT_LIMIT && func.param_count <= func.slot_count)
            .then_some(slots)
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
                Closure {
                    function: 1,
                    parent: None,
                },
                vec![old, Scalar::boolean(true)],
                &mut heap,
                Some(&mut visit),
                0,
            )
            .unwrap()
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
