//! Optional function-entry LLVM tier for bounded, scalar bytecode regions.

#[cfg(feature = "jit")]
use std::collections::BTreeMap;
use std::collections::HashMap;
use std::ffi::CString;
#[cfg(feature = "jit")]
use std::fmt::Write as _;

use mah_vm::decode::Program;
#[cfg(feature = "jit")]
use mah_vm::decode::{Addr, FunctionDecl, RawInstr};

#[cfg(feature = "aot-runner")]
use crate::aot::NativeImage;
#[cfg(feature = "jit")]
use crate::orc::OrcJit;
use crate::value::Scalar;

#[cfg(feature = "jit")]
const SLOT_LIMIT: usize = 256;
#[cfg(feature = "jit")]
const INSTRUCTION_LIMIT: usize = 256;
const FUNCTION_LIMIT: usize = 64;

#[cfg(feature = "jit")]
enum Instruction {
    Copy { src: usize, dest: usize },
    Constant { value: Scalar, dest: usize },
    Not { src: usize, dest: usize },
    Jump { target: usize },
    JumpFalse { cond: usize, target: usize },
    Return { slot: usize },
}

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
        let decoded = match program.code.get(pc)? {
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
            RawInstr::Jmp { target } if *target > pc => Instruction::Jump { target: *target },
            RawInstr::Jmpf { cond, target } if *target > pc => Instruction::JumpFalse {
                cond: slot(*cond)?,
                target: *target,
            },
            RawInstr::Ret { value } => Instruction::Return {
                slot: slot(*value)?,
            },
            _ => return None,
        };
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
    let mut ir = String::new();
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
        let ir = emit_ir(&symbol, entry, slots, region);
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
    ) -> Option<Scalar> {
        let func = program.functions.get(index)?;
        let slots = usize::try_from(func.slot_count).ok()?;
        if index == 0
            || func.rest != 0
            || func.param_count != frame.len() as u64
            || frame.len() > slots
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
        let value = *frame.get(result)?;
        self.native_calls += 1;
        Some(value)
    }

    pub(crate) fn compiled_count(&self) -> usize {
        self.compiled.len()
    }
}
