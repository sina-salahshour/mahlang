//! Active slots and the heap-backed lexical environment shared by closures.

use std::{
    mem,
    ops::{Deref, DerefMut},
};

use mah_vm::decode::{Addr, Program};

use crate::heap::Heap;
use crate::value::{Scalar, ScalarValue, scalar_roots};

#[derive(Clone, Copy)]
pub(crate) struct Closure {
    pub(crate) function: usize,
    pub(crate) parent: Option<Scalar>,
}

pub(crate) struct Frame {
    slots: Vec<ScalarValue>,
    parent: Option<Scalar>,
    captured: Option<Scalar>,
}

impl Frame {
    pub(crate) fn new(slots: Vec<ScalarValue>, parent: Option<Scalar>) -> Self {
        Self::with_capture(slots, parent, None)
    }

    pub(crate) fn with_capture(
        slots: Vec<ScalarValue>,
        parent: Option<Scalar>,
        captured: Option<Scalar>,
    ) -> Self {
        Self {
            slots,
            parent,
            captured,
        }
    }

    pub(crate) fn roots<'a>(
        &'a self,
        retval: Option<&'a ScalarValue>,
    ) -> impl Iterator<Item = Scalar> + 'a {
        scalar_roots(self, retval)
            .chain(self.parent)
            .chain(self.captured)
    }

    pub(crate) fn read(&self, heap: &Heap, (depth, slot): Addr) -> Option<ScalarValue> {
        let index = usize::try_from(slot).ok()?;
        if depth == 0 {
            self.slots.get(index).cloned()
        } else {
            heap.lexical_slots(self.parent?, depth)?.get(index).cloned()
        }
    }

    pub(crate) fn write(
        &mut self,
        heap: &mut Heap,
        (depth, slot): Addr,
        value: ScalarValue,
    ) -> Option<()> {
        let index = usize::try_from(slot).ok()?;
        if depth == 0 {
            *self.slots.get_mut(index)? = value;
        } else {
            *heap.lexical_slot_mut(self.parent?, depth, index)? = value;
        }
        Some(())
    }

    pub(crate) fn catch_throw(
        &mut self,
        program: &Program,
        heap: &mut Heap,
        pc: usize,
        value: ScalarValue,
    ) -> Option<usize> {
        let handler = program
            .handlers
            .iter()
            .find(|handler| (handler.start..handler.end).contains(&pc))?;
        if !heap
            .methods
            .implements_error(heap.dispatch_type(program, &value)?)
        {
            return None;
        }
        self.write(heap, (0, handler.slot), value)?;
        Some(handler.handler)
    }

    pub(crate) fn closure(
        &mut self,
        heap: &mut Heap,
        function: usize,
        retval: Option<&ScalarValue>,
    ) -> Option<ScalarValue> {
        if self.captured.is_none() {
            self.captured = Some(heap.allocate_frame(self.parent, self.roots(retval))?);
        }
        let closure = Closure {
            function,
            parent: self.captured,
        };
        heap.allocate_closure(closure, self.roots(retval))
            .map(ScalarValue::Small)
    }

    pub(crate) fn with_suspended<T>(
        &mut self,
        heap: &mut Heap,
        retval: Option<&ScalarValue>,
        run: impl FnOnce(&mut Heap) -> Option<T>,
    ) -> Option<T> {
        if let Some(environment) = self.captured {
            *heap.frame_slots_mut(environment)? = mem::take(&mut self.slots);
        }
        let result = heap.with_roots(self.roots(retval), run);
        if let Some(environment) = self.captured {
            self.slots = mem::take(heap.frame_slots_mut(environment)?);
        }
        result
    }

    pub(crate) fn finish(self, heap: &mut Heap) -> Option<()> {
        if let Some(environment) = self.captured {
            *heap.frame_slots_mut(environment)? = self.slots;
        }
        Some(())
    }
}

impl Deref for Frame {
    type Target = [ScalarValue];

    fn deref(&self) -> &Self::Target {
        &self.slots
    }
}

impl DerefMut for Frame {
    fn deref_mut(&mut self) -> &mut Self::Target {
        &mut self.slots
    }
}
