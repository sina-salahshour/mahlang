//! Runtime-owned handles and the ABI shared by JIT and AOT code.

use std::ffi::c_void;

use mah_vm::decode::Program;

use crate::value::Scalar;

pub(crate) const VERSION: u64 = 2;
pub(crate) const POLL: usize = 0;
pub(crate) const LOAD_STRING: usize = 1;

pub(crate) type Helper =
    unsafe extern "C" fn(*mut c_void, *mut Scalar, usize, usize, usize, usize, usize) -> u8;
pub(crate) type EntryPoint =
    unsafe extern "C" fn(*mut Scalar, *mut c_void, Helper, Option<Helper>) -> usize;

#[derive(Default)]
pub(crate) struct Heap {
    strings: Vec<Option<Box<str>>>,
}

impl Heap {
    pub(crate) fn allocate_string(&mut self, value: &str) -> Option<Scalar> {
        // A function can load the same literal on every loop iteration.
        // Strings are immutable, so reuse equal entries within this call.
        let index = match self
            .strings
            .iter()
            .position(|entry| entry.as_deref() == Some(value))
        {
            Some(index) => index,
            None => {
                let index = self.strings.len();
                self.strings.push(Some(value.into()));
                index
            }
        };
        Some(Scalar {
            payload: i64::try_from(index).ok()?,
            tag: Scalar::HANDLE_TAG,
        })
    }

    pub(crate) fn string(&self, handle: Scalar) -> Option<&str> {
        if handle.tag != Scalar::HANDLE_TAG {
            return None;
        }
        self.strings
            .get(usize::try_from(handle.payload).ok()?)
            .and_then(Option::as_deref)
    }
    #[cfg(all(test, feature = "jit"))]
    pub(crate) fn relocate_string(&mut self, old: Scalar) -> Scalar {
        let value = self.strings[old.payload as usize].take().unwrap();
        let moved: Box<str> = value.as_ref().into();
        let handle = Scalar {
            payload: self.strings.len() as i64,
            tag: old.tag,
        };
        self.strings.push(Some(moved));
        handle
    }
}

/// The visitor can update a handle in its registered frame slot. A
/// visitor that moves objects must apply the same relocation to all aliases.
pub(crate) type RootVisitor<'a> = dyn FnMut(usize, &mut Scalar, &mut Heap) + 'a;

pub(crate) struct Context<'a> {
    pub(crate) program: &'a Program,
    pub(crate) heap: &'a mut Heap,
    pub(crate) visitor: Option<&'a mut RootVisitor<'a>>,
}

pub(crate) unsafe extern "C" fn helper(
    ctx: *mut c_void,
    frame: *mut Scalar,
    count: usize,
    pc: usize,
    operation: usize,
    argument: usize,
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
            *slots.get_mut(dest)? = ctx.heap.allocate_string(value)?;
            Some(())
        })(),
        _ => None,
    };
    u8::from(result.is_some())
}
