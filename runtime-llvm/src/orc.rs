//! Ownership boundary for the LLVM 23.1 C API.

use std::ffi::{CStr, c_char, c_int, c_uint};
use std::marker::PhantomData;
use std::ptr::{self, NonNull};
use std::sync::Once;

enum Jit {}
enum JitBuilder {}
enum Dylib {}
enum ThreadContext {}
enum ThreadModule {}
enum Context {}
enum Module {}
enum MemoryBuffer {}
enum Error {}
enum Target {}
enum TargetMachine {}
enum TargetData {}

#[link(name = "libLLVM.so.23.1", kind = "dylib", modifiers = "+verbatim")]
unsafe extern "C" {
    fn LLVMGetVersion(major: *mut c_uint, minor: *mut c_uint, patch: *mut c_uint);
    fn LLVMInitializeX86TargetInfo();
    fn LLVMInitializeX86Target();
    fn LLVMInitializeX86TargetMC();
    fn LLVMInitializeX86AsmPrinter();

    fn LLVMOrcCreateLLJIT(out: *mut *mut Jit, builder: *mut JitBuilder) -> *mut Error;
    fn LLVMOrcDisposeLLJIT(jit: *mut Jit) -> *mut Error;
    fn LLVMOrcLLJITGetMainJITDylib(jit: *mut Jit) -> *mut Dylib;
    fn LLVMOrcLLJITGetTripleString(jit: *mut Jit) -> *const c_char;
    fn LLVMOrcLLJITGetDataLayoutStr(jit: *mut Jit) -> *const c_char;
    fn LLVMOrcCreateNewThreadSafeContextFromLLVMContext(ctx: *mut Context) -> *mut ThreadContext;
    fn LLVMOrcDisposeThreadSafeContext(ctx: *mut ThreadContext);
    fn LLVMOrcCreateNewThreadSafeModule(
        module: *mut Module,
        ctx: *mut ThreadContext,
    ) -> *mut ThreadModule;
    fn LLVMOrcLLJITAddLLVMIRModule(
        jit: *mut Jit,
        dylib: *mut Dylib,
        module: *mut ThreadModule,
    ) -> *mut Error;
    fn LLVMOrcLLJITLookup(jit: *mut Jit, address: *mut u64, name: *const c_char) -> *mut Error;
    fn LLVMConsumeError(error: *mut Error);

    fn LLVMContextCreate() -> *mut Context;
    fn LLVMContextDispose(ctx: *mut Context);
    fn LLVMCreateMemoryBufferWithMemoryRangeCopy(
        input: *const c_char,
        len: usize,
        name: *const c_char,
    ) -> *mut MemoryBuffer;
    fn LLVMDisposeMemoryBuffer(buffer: *mut MemoryBuffer);
    fn LLVMParseIRInContext2(
        ctx: *mut Context,
        buffer: *mut MemoryBuffer,
        module: *mut *mut Module,
        message: *mut *mut c_char,
    ) -> c_int;
    fn LLVMDisposeModule(module: *mut Module);
    fn LLVMSetTarget(module: *mut Module, triple: *const c_char);
    fn LLVMSetDataLayout(module: *mut Module, layout: *const c_char);
    fn LLVMVerifyModule(module: *mut Module, action: c_int, message: *mut *mut c_char) -> c_int;
    fn LLVMGetTargetFromTriple(
        triple: *const c_char,
        target: *mut *mut Target,
        error: *mut *mut c_char,
    ) -> c_int;
    fn LLVMCreateTargetMachine(
        target: *mut Target,
        triple: *const c_char,
        cpu: *const c_char,
        features: *const c_char,
        opt: c_int,
        reloc: c_int,
        code_model: c_int,
    ) -> *mut TargetMachine;
    fn LLVMDisposeTargetMachine(machine: *mut TargetMachine);
    fn LLVMCreateTargetDataLayout(machine: *mut TargetMachine) -> *mut TargetData;
    fn LLVMCopyStringRepOfTargetData(data: *mut TargetData) -> *mut c_char;
    fn LLVMDisposeTargetData(data: *mut TargetData);
    fn LLVMDisposeMessage(message: *mut c_char);
    fn LLVMTargetMachineEmitToFile(
        machine: *mut TargetMachine,
        module: *mut Module,
        filename: *const c_char,
        kind: c_int,
        error: *mut *mut c_char,
    ) -> c_int;
}

pub(super) fn emit_object(ir: &str, path: &CStr) -> Option<()> {
    const DEFAULT_OPT: c_int = 2;
    const PIC: c_int = 2;
    const DEFAULT_CODE_MODEL: c_int = 0;
    const RETURN_STATUS: c_int = 2;
    const OBJECT_FILE: c_int = 1;
    // Register the target and check the LLVM version through the same path as the JIT.
    let _jit = OrcJit::new()?;
    let triple = c"x86_64-unknown-linux-gnu";
    // SAFETY: this call owns the context, module and target machine. All
    // borrowed strings and output pointers stay valid for their calls.
    unsafe {
        let mut target = ptr::null_mut();
        if LLVMGetTargetFromTriple(triple.as_ptr(), &mut target, ptr::null_mut()) != 0 {
            return None;
        }
        let machine = NonNull::new(LLVMCreateTargetMachine(
            target,
            triple.as_ptr(),
            c"x86-64".as_ptr(),
            c"".as_ptr(),
            DEFAULT_OPT,
            PIC,
            DEFAULT_CODE_MODEL,
        ))?;
        let ctx = LLVMContextCreate();
        let buffer = LLVMCreateMemoryBufferWithMemoryRangeCopy(
            ir.as_ptr().cast(),
            ir.len(),
            c"mah".as_ptr(),
        );
        let mut module = ptr::null_mut();
        let parsed = LLVMParseIRInContext2(ctx, buffer, &mut module, ptr::null_mut());
        LLVMDisposeMemoryBuffer(buffer);
        let result = if parsed == 0 {
            let data = LLVMCreateTargetDataLayout(machine.as_ptr());
            let layout = LLVMCopyStringRepOfTargetData(data);
            LLVMSetTarget(module, triple.as_ptr());
            LLVMSetDataLayout(module, layout);
            LLVMDisposeMessage(layout);
            LLVMDisposeTargetData(data);
            let mut error = ptr::null_mut();
            let ok = LLVMVerifyModule(module, RETURN_STATUS, ptr::null_mut()) == 0
                && LLVMTargetMachineEmitToFile(
                    machine.as_ptr(),
                    module,
                    path.as_ptr(),
                    OBJECT_FILE,
                    &mut error,
                ) == 0;
            if !error.is_null() {
                LLVMDisposeMessage(error);
            }
            LLVMDisposeModule(module);
            ok.then_some(())
        } else {
            None
        };
        LLVMContextDispose(ctx);
        LLVMDisposeTargetMachine(machine.as_ptr());
        result
    }
}

pub(super) struct OrcJit {
    handle: NonNull<Jit>,
    // The JIT and its addresses are owned by one VM.
    _local: PhantomData<std::rc::Rc<()>>,
}

impl OrcJit {
    pub(super) fn new() -> Option<Self> {
        static INIT: Once = Once::new();
        // SAFETY: all version out-parameters are valid and LLVM target
        // registration is done once for the lifetime of the process.
        unsafe {
            let (mut major, mut minor, mut patch) = (0, 0, 0);
            LLVMGetVersion(&mut major, &mut minor, &mut patch);
            if (major, minor) != (23, 1) {
                return None;
            }
            INIT.call_once(|| {
                LLVMInitializeX86TargetInfo();
                LLVMInitializeX86Target();
                LLVMInitializeX86TargetMC();
                LLVMInitializeX86AsmPrinter();
            });
            let mut handle = ptr::null_mut();
            let error = LLVMOrcCreateLLJIT(&mut handle, ptr::null_mut());
            if !error.is_null() {
                LLVMConsumeError(error);
                return None;
            }
            Some(Self {
                handle: NonNull::new(handle)?,
                _local: PhantomData,
            })
        }
    }

    pub(super) fn compile(&mut self, ir: &str, name: &CStr) -> Option<usize> {
        const RETURN_STATUS: c_int = 2;
        // SAFETY: the buffers and context are exclusively owned until
        // explicitly transferred. ParseIRInContext2 borrows its buffer.
        unsafe {
            let ctx = LLVMContextCreate();
            let buffer = LLVMCreateMemoryBufferWithMemoryRangeCopy(
                ir.as_ptr().cast(),
                ir.len(),
                name.as_ptr(),
            );
            let mut module = ptr::null_mut();
            let parsed = LLVMParseIRInContext2(ctx, buffer, &mut module, ptr::null_mut());
            LLVMDisposeMemoryBuffer(buffer);
            if parsed != 0 {
                LLVMContextDispose(ctx);
                return None;
            }

            let jit = self.handle.as_ptr();
            LLVMSetTarget(module, LLVMOrcLLJITGetTripleString(jit));
            LLVMSetDataLayout(module, LLVMOrcLLJITGetDataLayoutStr(jit));
            if LLVMVerifyModule(module, RETURN_STATUS, ptr::null_mut()) != 0 {
                LLVMDisposeModule(module);
                LLVMContextDispose(ctx);
                return None;
            }

            // ORC takes ownership of the context and module. Our context
            // reference can then be released independently of the module.
            let thread_ctx = LLVMOrcCreateNewThreadSafeContextFromLLVMContext(ctx);
            let thread_module = LLVMOrcCreateNewThreadSafeModule(module, thread_ctx);
            LLVMOrcDisposeThreadSafeContext(thread_ctx);
            let error =
                LLVMOrcLLJITAddLLVMIRModule(jit, LLVMOrcLLJITGetMainJITDylib(jit), thread_module);
            if !error.is_null() {
                LLVMConsumeError(error);
                return None;
            }

            let mut address = 0;
            let error = LLVMOrcLLJITLookup(jit, &mut address, name.as_ptr());
            if !error.is_null() {
                LLVMConsumeError(error);
                return None;
            }
            (address != 0).then_some(address as usize)
        }
    }
}

impl Drop for OrcJit {
    fn drop(&mut self) {
        // SAFETY: the backend uniquely owns this handle and stops using
        // all of its native addresses before dropping it.
        unsafe {
            let error = LLVMOrcDisposeLLJIT(self.handle.as_ptr());
            if !error.is_null() {
                LLVMConsumeError(error);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn invalid_ir_leaves_the_jit_usable() {
        let mut jit = OrcJit::new().expect("LLVM 23.1 ORC is available");
        let invalid = "define i64 @probe(i1 %flag) {
            entry: br i1 %flag, label %yes, label %no
            yes: %value = add i64 1, 2
                 ret i64 %value
            no:  ret i64 %value
        }";
        assert!(jit.compile("not LLVM IR", c"probe").is_none());
        assert!(jit.compile(invalid, c"probe").is_none());
        assert!(
            jit.compile("define i64 @probe() { ret i64 0 }", c"probe")
                .is_some()
        );
    }
}
