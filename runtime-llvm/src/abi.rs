//! Runtime-owned handles and the ABI shared by JIT and AOT code.

use std::cell::OnceCell;
use std::ffi::c_void;

use mah_vm::decode::Program;

use crate::value::{Scalar, ScalarValue};

pub(crate) const VERSION: u64 = 3;
pub(crate) const POLL: usize = 0;
pub(crate) const LOAD_STRING: usize = 1;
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

pub(crate) struct ManagedString {
    text: Box<str>,
    char_count: OnceCell<usize>,
}

impl ManagedString {
    fn new(text: &str) -> Self {
        Self {
            text: text.into(),
            char_count: OnceCell::new(),
        }
    }

    fn char_count(&self) -> usize {
        *self.char_count.get_or_init(|| self.text.chars().count())
    }
}

#[derive(Default)]
pub(crate) struct Heap {
    strings: Vec<Option<ManagedString>>,
}

impl Heap {
    pub(crate) fn allocate_string(&mut self, value: &str) -> Option<Scalar> {
        // A function can load the same literal on every loop iteration.
        // Strings are immutable, so reuse equal entries within this call.
        let index = match self
            .strings
            .iter()
            .position(|entry| entry.as_ref().is_some_and(|entry| &*entry.text == value))
        {
            Some(index) => index,
            None => {
                let index = self.strings.len();
                self.strings.push(Some(ManagedString::new(value)));
                index
            }
        };
        Some(Scalar {
            payload: i64::try_from(index).ok()?,
            tag: Scalar::HANDLE_TAG,
        })
    }

    pub(crate) fn string(&self, handle: Scalar) -> Option<&str> {
        self.string_object(handle)
            .map(|object| object.text.as_ref())
    }

    pub(crate) fn string_object(&self, handle: Scalar) -> Option<&ManagedString> {
        if handle.tag != Scalar::HANDLE_TAG {
            return None;
        }
        self.strings
            .get(usize::try_from(handle.payload).ok()?)
            .and_then(Option::as_ref)
    }
    #[cfg(all(test, feature = "jit"))]
    pub(crate) fn relocate_string(&mut self, old: Scalar) -> Scalar {
        let value = self.strings[old.payload as usize].take().unwrap();
        let moved = ManagedString::new(&value.text);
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
            *slots.get_mut(aux)? = ctx.heap.allocate_string(value)?;
            Some(())
        })(),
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
