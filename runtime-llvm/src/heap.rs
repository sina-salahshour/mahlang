//! Nonmoving tracing heap for the standalone runtime.

use std::cell::OnceCell;

use mah_vm::decode::{Program, TypeBody};

use crate::value::Scalar;

const MIN_THRESHOLD: usize = 64;

pub(crate) struct ManagedString {
    pub(crate) text: Box<str>,
    char_count: OnceCell<usize>,
}

impl ManagedString {
    fn new(text: &str) -> Self {
        Self {
            text: text.into(),
            char_count: OnceCell::new(),
        }
    }

    pub(crate) fn char_count(&self) -> usize {
        *self.char_count.get_or_init(|| self.text.chars().count())
    }
}

enum Object {
    String(ManagedString),
    Struct {
        type_index: usize,
        fields: Vec<Scalar>,
    },
    Enum {
        type_index: usize,
        variant: usize,
        fields: Vec<Scalar>,
    },
    Vector(Vec<Scalar>),
    Map(Vec<(Scalar, Scalar)>),
}

pub(crate) struct Heap {
    objects: Vec<Option<Object>>,
    free: Vec<usize>,
    /// Immutable snapshot of roots in callers suspended across nested calls.
    suspended: Vec<Scalar>,
    live: usize,
    threshold: usize,
    pub(crate) collections: usize,
    pub(crate) reclaimed: usize,
}

impl Default for Heap {
    fn default() -> Self {
        Self {
            objects: Vec::new(),
            free: Vec::new(),
            suspended: Vec::new(),
            live: 0,
            threshold: MIN_THRESHOLD,
            collections: 0,
            reclaimed: 0,
        }
    }
}

impl Heap {
    pub(crate) fn with_roots<T>(
        &mut self,
        roots: impl IntoIterator<Item = Scalar>,
        run: impl FnOnce(&mut Self) -> T,
    ) -> T {
        let start = self.suspended.len();
        self.suspended.extend(
            roots
                .into_iter()
                .filter(|value| value.tag == Scalar::HANDLE_TAG),
        );
        let result = run(self);
        self.suspended.truncate(start);
        result
    }

    pub(crate) fn allocate_string(
        &mut self,
        value: &str,
        roots: impl IntoIterator<Item = Scalar>,
    ) -> Option<Scalar> {
        // Equal immutable strings may share a handle. The lookup is weak:
        // neither the literal pool nor this scan retains a managed object.
        if let Some(index) = self.objects.iter().position(
            |entry| matches!(entry, Some(Object::String(object)) if &*object.text == value),
        ) {
            return handle(index);
        }
        self.allocate(Object::String(ManagedString::new(value)), roots)
    }

    pub(crate) fn allocate_struct(
        &mut self,
        program: &Program,
        type_index: usize,
        fields: Vec<Scalar>,
        roots: impl IntoIterator<Item = Scalar>,
    ) -> Option<Scalar> {
        let TypeBody::Struct(names) = &program.declared_type(type_index)?.body else {
            return None;
        };
        if names.len() != fields.len() {
            return None;
        }
        self.allocate(Object::Struct { type_index, fields }, roots)
    }

    pub(crate) fn allocate_enum(
        &mut self,
        program: &Program,
        type_index: usize,
        variant: usize,
        fields: Vec<Scalar>,
        roots: impl IntoIterator<Item = Scalar>,
    ) -> Option<Scalar> {
        let ty = program.declared_type(type_index)?;
        let TypeBody::Enum(variants) = &ty.body else {
            return None;
        };
        let (variant_name, field_names) = variants.get(variant)?;
        if field_names.len() != fields.len() {
            return None;
        }
        if program.strings.get(ty.name)? == "Option"
            && program.strings.get(*variant_name)? == "none"
        {
            return Some(Scalar::NONE);
        }
        self.allocate(
            Object::Enum {
                type_index,
                variant,
                fields,
            },
            roots,
        )
    }

    pub(crate) fn allocate_vector(
        &mut self,
        items: Vec<Scalar>,
        roots: impl IntoIterator<Item = Scalar>,
    ) -> Option<Scalar> {
        self.allocate(Object::Vector(items), roots)
    }

    pub(crate) fn allocate_map(
        &mut self,
        pairs: Vec<(Scalar, Scalar)>,
        roots: impl IntoIterator<Item = Scalar>,
    ) -> Option<Scalar> {
        self.allocate(Object::Map(pairs), roots)
    }

    fn allocate(
        &mut self,
        object: Object,
        roots: impl IntoIterator<Item = Scalar>,
    ) -> Option<Scalar> {
        if self.live >= self.threshold {
            let edges = match &object {
                Object::Struct { fields, .. } | Object::Enum { fields, .. } => fields.clone(),
                Object::Vector(items) => items.clone(),
                Object::Map(pairs) => pairs
                    .iter()
                    .flat_map(|(key, value)| [*key, *value])
                    .collect(),
                Object::String(_) => Vec::new(),
            };
            self.collect(roots.into_iter().chain(edges));
        }
        let index = if let Some(index) = self.free.pop() {
            self.objects[index] = Some(object);
            index
        } else {
            let index = self.objects.len();
            self.objects.push(Some(object));
            index
        };
        self.live += 1;
        handle(index)
    }

    fn object(&self, value: Scalar) -> Option<&Object> {
        self.objects
            .get(handle_index(value)?)
            .and_then(Option::as_ref)
    }

    pub(crate) fn string(&self, value: Scalar) -> Option<&str> {
        self.string_object(value).map(|object| object.text.as_ref())
    }

    pub(crate) fn string_object(&self, value: Scalar) -> Option<&ManagedString> {
        match self.object(value)? {
            Object::String(string) => Some(string),
            Object::Struct { .. } => None,
            Object::Enum { .. } => None,
            Object::Vector(_) | Object::Map(_) => None,
        }
    }

    pub(crate) fn truthy(&self, value: Scalar) -> Option<bool> {
        Some(match self.object(value)? {
            Object::String(string) => !string.text.is_empty(),
            Object::Struct { .. } => true,
            Object::Enum { .. } => true,
            Object::Vector(_) | Object::Map(_) => true,
        })
    }

    fn field_index(&self, program: &Program, value: Scalar, name: usize) -> Option<usize> {
        let names = match self.object(value)? {
            Object::Struct { type_index, .. } => {
                let TypeBody::Struct(names) = &program.declared_type(*type_index)?.body else {
                    return None;
                };
                names
            }
            Object::Enum {
                type_index,
                variant,
                ..
            } => {
                let TypeBody::Enum(variants) = &program.declared_type(*type_index)?.body else {
                    return None;
                };
                &variants.get(*variant)?.1
            }
            Object::String(_) => return None,
            Object::Vector(_) | Object::Map(_) => return None,
        };
        let key = program.strings.get(name)?;
        names
            .iter()
            .position(|index| program.strings.get(*index) == Some(key))
    }

    pub(crate) fn get_field(&self, program: &Program, recv: Scalar, name: usize) -> Option<Scalar> {
        let index = self.field_index(program, recv, name)?;
        let fields = match self.object(recv)? {
            Object::Struct { fields, .. } | Object::Enum { fields, .. } => fields,
            Object::String(_) => return None,
            Object::Vector(_) | Object::Map(_) => return None,
        };
        fields.get(index).copied()
    }

    pub(crate) fn set_field(
        &mut self,
        program: &Program,
        recv: Scalar,
        name: usize,
        value: Scalar,
    ) -> Option<()> {
        let index = self.field_index(program, recv, name)?;
        let fields = match self.objects.get_mut(handle_index(recv)?)?.as_mut()? {
            Object::Struct { fields, .. } | Object::Enum { fields, .. } => fields,
            Object::String(_) => return None,
            Object::Vector(_) | Object::Map(_) => return None,
        };
        *fields.get_mut(index)? = value;
        Some(())
    }

    pub(crate) fn index(&self, recv: Scalar, key: Scalar) -> Option<Scalar> {
        match self.object(recv)? {
            Object::Vector(items) => Some(
                sequence_index(items.len(), key)?
                    .and_then(|index| items.get(index).copied())
                    .unwrap_or(Scalar::NONE),
            ),
            Object::Map(pairs) => {
                if !valid_map_key(key, self) {
                    return None;
                }
                pairs
                    .iter()
                    .rev()
                    .find(|(candidate, _)| map_key_equal(*candidate, key, self))
                    .map(|(_, value)| *value)
                    .or(Some(Scalar::NONE))
            }
            _ => None,
        }
    }

    pub(crate) fn index_assign(&mut self, recv: Scalar, key: Scalar, value: Scalar) -> Option<()> {
        let index = handle_index(recv)?;
        let map_position = match self.object(recv)? {
            Object::Map(pairs) if valid_map_key(key, self) => Some(
                pairs
                    .iter()
                    .position(|(candidate, _)| map_key_equal(*candidate, key, self)),
            ),
            Object::Map(_) => return None,
            Object::Vector(items) => Some(sequence_index(items.len(), key)?),
            _ => return None,
        };
        let object = self.objects.get_mut(index)?.as_mut()?;
        match object {
            Object::Vector(items) => {
                *items.get_mut(map_position??)? = value;
            }
            Object::Map(pairs) => {
                if let Some(pos) = map_position? {
                    pairs.get_mut(pos)?.1 = value;
                } else {
                    pairs.push((key, value));
                }
            }
            _ => return None,
        }
        Some(())
    }

    pub(crate) fn matches_struct(
        &self,
        program: &Program,
        recv: Scalar,
        type_index: usize,
    ) -> Option<bool> {
        let Some(Object::Struct {
            type_index: actual, ..
        }) = self.object(recv)
        else {
            return Some(false);
        };
        Some(program.declared_type(*actual)?.name == program.declared_type(type_index)?.name)
    }

    pub(crate) fn matches_enum(
        &self,
        program: &Program,
        recv: Scalar,
        type_index: usize,
        variant: usize,
    ) -> Option<bool> {
        if recv.tag == Scalar::NONE.tag && recv.payload == Scalar::NONE.payload {
            let ty = program.declared_type(type_index)?;
            let TypeBody::Enum(variants) = &ty.body else {
                return Some(false);
            };
            return Some(
                program.strings.get(ty.name)? == "Option"
                    && variants.get(variant).is_some_and(|(name, _)| {
                        program
                            .strings
                            .get(*name)
                            .is_some_and(|name| name == "none")
                    }),
            );
        }
        let Some(Object::Enum {
            type_index: actual_type,
            variant: actual_variant,
            ..
        }) = self.object(recv)
        else {
            return Some(false);
        };
        Some(
            program.declared_type(*actual_type)?.name == program.declared_type(type_index)?.name
                && *actual_variant == variant,
        )
    }

    pub(crate) fn matches_type(
        &self,
        program: &Program,
        recv: Scalar,
        type_index: usize,
    ) -> Option<bool> {
        let expected = program.declared_type(type_index)?;
        match &expected.body {
            TypeBody::Struct(_) => self.matches_struct(program, recv, type_index),
            TypeBody::Enum(_) => {
                if recv.tag == Scalar::NONE.tag && recv.payload == Scalar::NONE.payload {
                    return Some(program.strings.get(expected.name)? == "Option");
                }
                let Some(Object::Enum {
                    type_index: actual, ..
                }) = self.object(recv)
                else {
                    return Some(false);
                };
                Some(program.declared_type(*actual)?.name == expected.name)
            }
        }
    }

    /// Stop the mutator, mark from active and suspended frames, then
    /// return every unmarked slot to the free list. Handles never move.
    fn collect(&mut self, roots: impl IntoIterator<Item = Scalar>) {
        let mut marked = vec![false; self.objects.len()];
        let mut pending = Vec::new();
        let mark = |value, marked: &mut [bool], pending: &mut Vec<usize>| {
            if let Some(index) = handle_index(value)
                && self.objects.get(index).is_some_and(Option::is_some)
                && !marked[index]
            {
                marked[index] = true;
                pending.push(index);
            }
        };
        for root in roots.into_iter().chain(self.suspended.iter().copied()) {
            mark(root, &mut marked, &mut pending);
        }
        while let Some(index) = pending.pop() {
            match &self.objects[index] {
                Some(Object::Struct { fields, .. } | Object::Enum { fields, .. }) => {
                    for &edge in fields {
                        mark(edge, &mut marked, &mut pending);
                    }
                }
                Some(Object::Vector(items)) => {
                    for &edge in items {
                        mark(edge, &mut marked, &mut pending);
                    }
                }
                Some(Object::Map(pairs)) => {
                    for &(key, value) in pairs {
                        mark(key, &mut marked, &mut pending);
                        mark(value, &mut marked, &mut pending);
                    }
                }
                _ => {}
            }
        }
        for (index, (object, marked)) in self.objects.iter_mut().zip(marked).enumerate() {
            if !marked && object.take().is_some() {
                self.free.push(index);
                self.live -= 1;
                self.reclaimed += 1;
            }
        }
        self.collections += 1;
        self.threshold = self.live.saturating_mul(2).max(MIN_THRESHOLD);
    }

    #[cfg(all(test, feature = "jit"))]
    pub(crate) fn relocate_string(&mut self, old: Scalar) -> Scalar {
        let Object::String(value) = self.objects[handle_index(old).unwrap()].take().unwrap() else {
            unreachable!("test visitor only relocates strings")
        };
        let index = self.objects.len();
        self.objects
            .push(Some(Object::String(ManagedString::new(&value.text))));
        handle(index).unwrap()
    }
}

fn handle(index: usize) -> Option<Scalar> {
    Some(Scalar {
        payload: i64::try_from(index).ok()?,
        tag: Scalar::HANDLE_TAG,
    })
}

fn handle_index(value: Scalar) -> Option<usize> {
    (value.tag == Scalar::HANDLE_TAG)
        .then(|| usize::try_from(value.payload).ok())
        .flatten()
}

fn sequence_index(len: usize, key: Scalar) -> Option<Option<usize>> {
    if key.tag != Scalar::NUMBER_TAG {
        return None;
    }
    let length = i64::try_from(len).ok()?;
    let position = if key.payload < 0 {
        key.payload.checked_add(length)?
    } else {
        key.payload
    };
    Some((position >= 0 && position < length).then_some(position as usize))
}

fn valid_map_key(key: Scalar, heap: &Heap) -> bool {
    matches!(key.tag, Scalar::BOOL_TAG | Scalar::NUMBER_TAG)
        || (key.tag == Scalar::HANDLE_TAG && heap.string(key).is_some())
}

fn map_key_equal(left: Scalar, right: Scalar, heap: &Heap) -> bool {
    if left.tag != right.tag {
        return false;
    }
    if left.tag == Scalar::HANDLE_TAG {
        return heap.string(left) == heap.string(right);
    }
    left.payload == right.payload
}
