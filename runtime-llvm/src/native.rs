//! Optional function-entry LLVM tier for bounded, scalar bytecode regions.

#[cfg(feature = "jit")]
use std::collections::BTreeMap;
use std::collections::HashMap;
use std::ffi::CString;
#[cfg(feature = "jit")]
use std::fmt::Write as _;

#[cfg(feature = "jit")]
use mah_vm::decode::FunctionDecl;
use mah_vm::decode::Program;
use mah_vm::decode::{Addr, BinOp, RawInstr};

#[cfg(feature = "aot-runner")]
use crate::aot::NativeImage;
#[cfg(feature = "jit")]
use crate::orc::OrcJit;
use crate::value::{Scalar, ScalarValue};

const SLOT_LIMIT: usize = 256;
#[cfg(feature = "jit")]
const INSTRUCTION_LIMIT: usize = 256;
const FUNCTION_LIMIT: usize = 64;

#[derive(Clone, Copy)]
enum Instruction {
    Copy {
        src: usize,
        dest: usize,
    },
    Constant {
        value: Scalar,
        dest: usize,
    },
    Not {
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
    Return {
        slot: usize,
    },
}

#[derive(Clone, Copy)]
enum Binary {
    Add,
    Sub,
    Mul,
    Lt,
    Le,
    Gt,
    Ge,
}

impl Binary {
    fn decode(op: &BinOp) -> Option<Self> {
        Some(match op {
            BinOp::Add => Self::Add,
            BinOp::Sub => Self::Sub,
            BinOp::Mul => Self::Mul,
            BinOp::Lt => Self::Lt,
            BinOp::Le => Self::Le,
            BinOp::Gt => Self::Gt,
            BinOp::Ge => Self::Ge,
            _ => return None,
        })
    }

    fn evaluate(self, a: &ScalarValue, b: &ScalarValue) -> Option<ScalarValue> {
        let (a, b) = (a.number()?, b.number()?);
        let value = match self {
            Self::Add => a.add(&b),
            Self::Sub => a.sub(&b),
            Self::Mul => a.mul(&b),
            Self::Lt => return Some(ScalarValue::boolean(a < b)),
            Self::Le => return Some(ScalarValue::boolean(a <= b)),
            Self::Gt => return Some(ScalarValue::boolean(a > b)),
            Self::Ge => return Some(ScalarValue::boolean(a >= b)),
        };
        Some(ScalarValue::from_number(value.ok()?))
    }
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
            Instruction::JumpFalse { target, .. } => {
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
        RawInstr::Loadk { k, dest } => Instruction::Constant {
            value: Scalar::from_const(program.constants.get(*k)?, &program.strings)?,
            dest: slot(*dest)?,
        },
        RawInstr::Not { a, dest } => Instruction::Not {
            src: slot(*a)?,
            dest: slot(*dest)?,
        },
        RawInstr::Jmp { target } => Instruction::Jump { target: *target },
        RawInstr::Jmpf { cond, target } => Instruction::JumpFalse {
            cond: slot(*cond)?,
            target: *target,
        },
        RawInstr::BinOp { op, a, b, dest } => Instruction::Binary {
            op: Binary::decode(op)?,
            a: slot(*a)?,
            b: slot(*b)?,
            dest: slot(*dest)?,
        },
        RawInstr::Ret { value } => Instruction::Return {
            slot: slot(*value)?,
        },
        _ => return None,
    })
}

fn resume(program: &Program, mut pc: usize, frame: Vec<Scalar>) -> Option<ScalarValue> {
    let mut frame: Vec<_> = frame.into_iter().map(ScalarValue::Small).collect();
    let slots = frame.len();
    let slot = |addr: Addr| {
        let index = usize::try_from(addr.1).ok()?;
        (addr.0 == 0 && index < slots).then_some(index)
    };
    loop {
        match decode_instruction(program, pc, slot)? {
            Instruction::Copy { src, dest } => frame[dest] = frame[src].clone(),
            Instruction::Constant { value, dest } => frame[dest] = ScalarValue::Small(value),
            Instruction::Not { src, dest } => {
                frame[dest] = ScalarValue::boolean(!frame[src].truthy())
            }
            Instruction::Binary { op, a, b, dest } => {
                frame[dest] = op.evaluate(&frame[a], &frame[b])?
            }
            Instruction::Jump { target } => {
                pc = target;
                continue;
            }
            Instruction::JumpFalse { cond, target } if !frame[cond].truthy() => {
                pc = target;
                continue;
            }
            Instruction::JumpFalse { .. } => {}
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
    let mut ir = format!("define i64 @{symbol}(ptr %frame) {{\nentry:\n");
    for slot in 0..slots {
        writeln!(
            ir,
            "  %s{slot} = getelementptr {{i64, i64}}, ptr %frame, i64 {slot}"
        )
        .unwrap();
    }
    writeln!(ir, "  br label %pc{entry}").unwrap();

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
            Instruction::Not { src, dest } => {
                writeln!(ir, "  %v{pc} = load i64, ptr %s{src}").unwrap();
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
            Instruction::Binary { op, a, b, dest } => {
                let number = Scalar::NUMBER_TAG;
                writeln!(ir,
                    "  %a{pc} = load {{i64, i64}}, ptr %s{a}\n  %b{pc} = load {{i64, i64}}, ptr %s{b}\n  %at{pc} = extractvalue {{i64, i64}} %a{pc}, 1\n  %bt{pc} = extractvalue {{i64, i64}} %b{pc}, 1\n  %an{pc} = icmp eq i64 %at{pc}, {number}\n  %bn{pc} = icmp eq i64 %bt{pc}, {number}\n  %num{pc} = and i1 %an{pc}, %bn{pc}\n  br i1 %num{pc}, label %op{pc}, label %guard{pc}\nguard{pc}:\n  ret i64 {}\nop{pc}:\n  %av{pc} = extractvalue {{i64, i64}} %a{pc}, 0\n  %bv{pc} = extractvalue {{i64, i64}} %b{pc}, 0", GUARD_EXIT | pc
                ).unwrap();
                let (tag, op_name) = match op {
                    Binary::Add => (number, "sadd"),
                    Binary::Sub => (number, "ssub"),
                    Binary::Mul => (number, "smul"),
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
            Instruction::Jump { target } => writeln!(ir, "  br label %pc{target}").unwrap(),
            Instruction::JumpFalse { cond, target } => {
                writeln!(
                    ir,
                    "  %v{pc} = load i64, ptr %s{cond}\n  %cond{pc} = icmp ne i64 %v{pc}, 0"
                )
                .unwrap();
                writeln!(ir, "  br i1 %cond{pc}, label %pc{next}, label %pc{target}").unwrap();
            }
            Instruction::Return { slot } => writeln!(ir, "  ret i64 {slot}").unwrap(),
        }
    }
    ir.push_str("}\n");
    ir
}

pub(crate) type EntryPoint = unsafe extern "C" fn(*mut Scalar) -> usize;

#[cfg(feature = "jit")]
pub(crate) fn emit_aot_ir(program: &Program, bytecode: &[u8]) -> String {
    let mut ir = INTRINSICS.to_owned();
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
    ir
}

pub(crate) struct Backend {
    #[cfg(feature = "jit")]
    jit: OrcJit,
    #[cfg(feature = "aot-runner")]
    image: NativeImage,
    compiled: HashMap<usize, EntryPoint>,
    pub(crate) native_calls: usize,
    pub(crate) guard_exits: usize,
}

impl Backend {
    pub(crate) fn new(_bytecode: &[u8]) -> Option<Self> {
        Some(Self {
            #[cfg(feature = "jit")]
            jit: OrcJit::new()?,
            #[cfg(feature = "aot-runner")]
            image: NativeImage::load(_bytecode)?,
            compiled: HashMap::new(),
            native_calls: 0,
            guard_exits: 0,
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

    pub(crate) fn call(
        &mut self,
        program: &Program,
        index: usize,
        mut frame: Vec<Scalar>,
    ) -> Option<ScalarValue> {
        let func = program.functions.get(index)?;
        let slots = usize::try_from(func.slot_count).ok()?;
        if index == 0
            || func.rest != 0
            || func.param_count != frame.len() as u64
            || frame.len() > slots
            || slots > SLOT_LIMIT
        {
            return None;
        }
        let entry = match self.compiled.get(&index) {
            Some(&entry) => entry,
            None => {
                if self.compiled.len() == FUNCTION_LIMIT {
                    return None;
                }
                #[cfg(feature = "jit")]
                let entry = self.compile(program, index, func, slots)?;
                #[cfg(feature = "aot-runner")]
                let entry = self
                    .image
                    .entry(&CString::new(format!("mah_function_{index}")).ok()?)?;
                self.compiled.insert(index, entry);
                entry
            }
        };
        frame.resize(slots, Scalar::NONE);

        // SAFETY: the validated region only accesses initialized scalar
        // slots in this buffer and has no callbacks or escaping references.
        let result = unsafe { entry(frame.as_mut_ptr()) };
        self.native_calls += 1;
        if result & GUARD_EXIT != 0 {
            self.guard_exits += 1;
            return resume(program, result & !GUARD_EXIT, frame);
        }
        Some(ScalarValue::Small(*frame.get(result)?))
    }

    pub(crate) fn compiled_count(&self) -> usize {
        self.compiled.len()
    }
}
