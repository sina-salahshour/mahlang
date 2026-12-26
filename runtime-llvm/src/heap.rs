//! Nonmoving tracing heap for the standalone runtime.

use std::cell::OnceCell;
use std::collections::HashMap;
use std::ops::Range;

use mah_vm::decimal::Decimal;
use mah_vm::decode::{Program, RUNTIME_ERROR_VARIANTS, TypeBody};

use crate::frame::Closure;
use crate::method::MethodRegistry;
use crate::value::{Scalar, ScalarValue};
use crate::{Execution, RuntimeFault};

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
    Decimal(Decimal),
    Closure(Closure),
    Frame {
        parent: Option<Scalar>,
        slots: Vec<ScalarValue>,
    },
    String(ManagedString),
    Struct {
        type_index: usize,
        fields: Vec<ScalarValue>,
    },
    Enum {
        type_index: usize,
        variant: usize,
        fields: Vec<ScalarValue>,
    },
    Vector(Vec<ScalarValue>),
    Map(Vec<(ScalarValue, ScalarValue)>),
}

pub(crate) struct Heap {
    objects: Vec<Option<Object>>,
    free: Vec<usize>,
    /// Immutable snapshot of roots in callers suspended across nested calls.
    suspended: Vec<Scalar>,
    live: usize,
    threshold: usize,
    pub(crate) methods: MethodRegistry,
    type_hooks: HashMap<String, ScalarValue>,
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
            methods: MethodRegistry::default(),
            type_hooks: HashMap::new(),
            collections: 0,
            reclaimed: 0,
        }
    }
}

struct DisplayPath {
    active: Vec<usize>,
    start: usize,
}

impl Heap {
    pub(crate) fn allocate_decimal(
        &mut self,
        value: Decimal,
        roots: impl IntoIterator<Item = Scalar>,
    ) -> Option<Scalar> {
        self.allocate(Object::Decimal(value), roots)
    }

    pub(crate) fn decimal(&self, handle: Scalar) -> Option<&Decimal> {
        let Object::Decimal(value) = self.object(handle)? else {
            return None;
        };
        Some(value)
    }

    pub(crate) fn allocate_frame(
        &mut self,
        parent: Option<Scalar>,
        roots: impl IntoIterator<Item = Scalar>,
    ) -> Option<Scalar> {
        self.allocate(
            Object::Frame {
                parent,
                slots: Vec::new(),
            },
            roots,
        )
    }

    pub(crate) fn allocate_closure(
        &mut self,
        closure: Closure,
        roots: impl IntoIterator<Item = Scalar>,
    ) -> Option<Scalar> {
        self.allocate(Object::Closure(closure), roots)
    }

    pub(crate) fn closure(&self, handle: Scalar) -> Option<Closure> {
        let Object::Closure(closure) = self.object(handle)? else {
            return None;
        };
        Some(*closure)
    }

    pub(crate) fn dispatch_type<'a>(
        &self,
        program: &'a Program,
        value: &ScalarValue,
    ) -> Option<&'a str> {
        let Some(value) = value.small() else {
            return Some("Number");
        };
        Some(match value.tag {
            Scalar::BOOL_TAG => "Bool",
            Scalar::NUMBER_TAG => "Number",
            Scalar::TYPE_TAG => "Type",
            Scalar::HANDLE_TAG => match self.object(value)? {
                Object::Decimal(_) => "Number",
                Object::Closure(_) => "Function",
                Object::String(_) => "String",
                Object::Enum { type_index, .. } => enum_type_name(program, *type_index)?,
                Object::Struct { type_index, .. } => program
                    .strings
                    .get(program.declared_type(*type_index)?.name)?,
                Object::Vector(_) => "Vector",
                Object::Map(_) => "Map",
                Object::Frame { .. } => return None,
            },
            0 => "Option",
            _ => return None,
        })
    }

    pub(crate) fn hooks_of(&self, program: &Program, value: &ScalarValue) -> ScalarValue {
        if !self.type_hooks.is_empty()
            && let Some(Object::Struct { type_index, .. }) =
                value.small().and_then(|value| self.object(value))
            && let Some(name) = program
                .declared_type(*type_index)
                .and_then(|ty| program.strings.get(ty.name))
            && let Some(hooks) = self.type_hooks.get(name)
        {
            return hooks.clone();
        }
        ScalarValue::Small(Scalar::NONE)
    }

    pub(crate) fn set_type_hooks(
        &mut self,
        program: &Program,
        ty: &ScalarValue,
        hooks: &ScalarValue,
        pc: usize,
    ) -> Execution<ScalarValue> {
        let Some((kind, index)) = ty.small().and_then(Scalar::type_parts) else {
            let actual = self.dispatch_type(program, ty)?;
            return Some(Err(RuntimeFault {
                pc,
                message: format!("hooks.set_type: expected a Type, got {actual}"),
            }));
        };
        let name = type_value_name(program, kind, index)?;
        if kind != 0
            || !program
                .declared_type(index)
                .is_some_and(|ty| matches!(ty.body, TypeBody::Struct(_)))
        {
            return Some(Err(RuntimeFault {
                pc,
                message: format!("hooks.set_type: {} isn't a struct", display_type(name)),
            }));
        }
        self.type_hooks.insert(name.to_owned(), hooks.clone());
        Some(Ok(ScalarValue::Small(Scalar::NONE)))
    }

    pub(crate) fn frame_slots_mut(&mut self, handle: Scalar) -> Option<&mut Vec<ScalarValue>> {
        let Object::Frame { slots, .. } = self.objects.get_mut(handle_index(handle)?)?.as_mut()?
        else {
            return None;
        };
        Some(slots)
    }

    fn lexical_frame(&self, mut handle: Scalar, depth: u64) -> Option<Scalar> {
        for _ in 1..depth {
            let Object::Frame { parent, .. } = self.object(handle)? else {
                return None;
            };
            handle = (*parent)?;
        }
        Some(handle)
    }

    pub(crate) fn lexical_slots(&self, parent: Scalar, depth: u64) -> Option<&[ScalarValue]> {
        let Object::Frame { slots, .. } = self.object(self.lexical_frame(parent, depth)?)? else {
            return None;
        };
        Some(slots)
    }

    pub(crate) fn lexical_slot_mut(
        &mut self,
        parent: Scalar,
        depth: u64,
        index: usize,
    ) -> Option<&mut ScalarValue> {
        self.frame_slots_mut(self.lexical_frame(parent, depth)?)?
            .get_mut(index)
    }

    pub(crate) fn spread(&mut self, target: Scalar, source: Scalar, keyword: bool) -> Option<()> {
        if keyword {
            let Object::Map(pairs) = self.object(source)? else {
                return None;
            };
            for (key, value) in pairs.clone() {
                self.string(key.small()?)?;
                if self.map_has(target, &key)? {
                    return None;
                }
                self.index_assign(target, key, value)?;
            }
        } else {
            let Object::Vector(items) = self.object(source)? else {
                return None;
            };
            let items = items.clone();
            let Object::Vector(target) = self.objects.get_mut(handle_index(target)?)?.as_mut()?
            else {
                return None;
            };
            target.extend(items);
        }
        Some(())
    }

    pub(crate) fn spread_arguments(
        &self,
        positional: Scalar,
        keywords: Scalar,
    ) -> Option<(Vec<ScalarValue>, Vec<(String, ScalarValue)>)> {
        let Object::Vector(positional) = self.object(positional)? else {
            return None;
        };
        let Object::Map(keywords) = self.object(keywords)? else {
            return None;
        };
        let keywords = keywords
            .iter()
            .map(|(key, value)| Some((self.string(key.small()?)?.to_owned(), value.clone())))
            .collect::<Option<_>>()?;
        Some((positional.clone(), keywords))
    }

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

    pub(crate) fn allocate_type_name(
        &mut self,
        program: &Program,
        value: &ScalarValue,
        roots: impl IntoIterator<Item = Scalar>,
    ) -> Option<Scalar> {
        let name = if value
            .small()
            .is_some_and(|value| value.tag == Scalar::NONE.tag)
        {
            "None"
        } else {
            display_type(self.dispatch_type(program, value)?)
        };
        self.allocate_string(name, roots)
    }

    pub(crate) fn allocate_string_chars(
        &mut self,
        value: Scalar,
        roots: impl IntoIterator<Item = Scalar>,
    ) -> Option<Scalar> {
        let string = self.string_object(value)?;
        let mut items = Vec::with_capacity(string.char_count());
        let text = string.text.clone();
        self.with_roots(roots, |heap| {
            let mut chars = HashMap::new();
            for ch in text.chars() {
                let handle = if let Some(&handle) = chars.get(&ch) {
                    handle
                } else {
                    // Reuse equal characters in this split and keep them live
                    // while allocating the rest of the vector's elements.
                    let mut utf8 = [0; 4];
                    let string = ManagedString::new(ch.encode_utf8(&mut utf8));
                    let handle = heap.allocate(Object::String(string), chars.values().copied())?;
                    chars.insert(ch, handle);
                    handle
                };
                items.push(ScalarValue::Small(handle));
            }
            heap.allocate_vector(items, std::iter::empty())
        })
    }

    pub(crate) fn allocate_struct(
        &mut self,
        program: &Program,
        type_index: usize,
        fields: Vec<ScalarValue>,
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
        fields: Vec<ScalarValue>,
        roots: impl IntoIterator<Item = Scalar>,
    ) -> Option<Scalar> {
        if type_index == 0 {
            return match (variant, fields.len()) {
                (0, 0) => Some(Scalar::NONE),
                (1, 1) => self.allocate(
                    Object::Enum {
                        type_index,
                        variant,
                        fields,
                    },
                    roots,
                ),
                _ => None,
            };
        }
        if type_index == 2 && program.minor >= 4 {
            RUNTIME_ERROR_VARIANTS.get(variant)?;
            if fields.len() != 1 {
                return None;
            }
        } else {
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
        items: Vec<ScalarValue>,
        roots: impl IntoIterator<Item = Scalar>,
    ) -> Option<Scalar> {
        self.allocate(Object::Vector(items), roots)
    }

    pub(crate) fn allocate_map(
        &mut self,
        pairs: Vec<(ScalarValue, ScalarValue)>,
        roots: impl IntoIterator<Item = Scalar>,
    ) -> Option<Result<Scalar, ScalarValue>> {
        let mut entries: Vec<(ScalarValue, ScalarValue)> = Vec::with_capacity(pairs.len());
        for (key, value) in pairs {
            if !valid_map_key(&key, self) {
                return Some(Err(key));
            }
            if let Some((_, previous)) = entries
                .iter_mut()
                .find(|(candidate, _)| map_key_equal(candidate, &key, self))
            {
                *previous = value;
            } else {
                entries.push((key, value));
            }
        }
        self.allocate(Object::Map(entries), roots).map(Ok)
    }

    fn allocate(
        &mut self,
        object: Object,
        roots: impl IntoIterator<Item = Scalar>,
    ) -> Option<Scalar> {
        if self.live >= self.threshold {
            let edges = match &object {
                Object::Struct { fields, .. } | Object::Enum { fields, .. } => {
                    fields.iter().filter_map(ScalarValue::small).collect()
                }
                Object::Vector(items) => items.iter().filter_map(ScalarValue::small).collect(),
                Object::Map(pairs) => pairs
                    .iter()
                    .flat_map(|(key, value)| [key.small(), value.small()])
                    .flatten()
                    .collect(),
                Object::String(_) | Object::Decimal(_) => Vec::new(),
                Object::Closure(closure) => closure.parent.into_iter().collect(),
                Object::Frame { parent, slots } => parent
                    .iter()
                    .copied()
                    .chain(slots.iter().filter_map(ScalarValue::small))
                    .collect(),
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
            _ => None,
        }
    }

    pub(crate) fn truthy(&self, value: Scalar) -> Option<bool> {
        Some(match self.object(value)? {
            Object::String(string) => !string.text.is_empty(),
            Object::Decimal(value) => !value.is_zero(),
            Object::Struct { .. } => true,
            Object::Enum { .. } => true,
            Object::Vector(_) | Object::Map(_) => true,
            Object::Closure(_) => true,
            Object::Frame { .. } => return None,
        })
    }

    pub(crate) fn collection_len(&self, value: Scalar) -> Option<usize> {
        match self.object(value)? {
            Object::String(string) => Some(string.char_count()),
            Object::Vector(items) => Some(items.len()),
            Object::Map(pairs) => Some(pairs.len()),
            _ => None,
        }
    }

    pub(crate) fn write_value(
        &self,
        program: &Program,
        value: &ScalarValue,
        output: &mut String,
    ) -> Option<()> {
        let mut path = DisplayPath { active: Vec::new(), start: output.len() };
        self.write_value_at(program, value, output, &mut path)
    }

    fn write_value_at(
        &self,
        program: &Program,
        value: &ScalarValue,
        output: &mut String,
        path: &mut DisplayPath,
    ) -> Option<()> {
        use std::fmt::Write as _;

        // Let the reference VM report display-limit errors. Stop traversing
        // shared children as soon as the current value exceeds its budget.
        if output.len() - path.start > 1 << 20 {
            return None;
        }
        let type_name = self.dispatch_type(program, value)?;
        if self.methods.overrides_printable(type_name) {
            return None;
        }
        let value = match value {
            ScalarValue::Decimal(value) => {
                output.push_str(&value.format());
                return Some(());
            }
            ScalarValue::Small(value) if value.tag == Scalar::TYPE_TAG => {
                let (kind, index) = value.type_parts()?;
                output.push_str(display_type(type_value_name(program, kind, index)?));
                return Some(());
            }
            ScalarValue::Small(value) if value.tag != Scalar::HANDLE_TAG => {
                return value.write(output);
            }
            ScalarValue::Small(value) => *value,
        };
        let object = self.object(value)?;
        match object {
            Object::String(string) => {
                output.push_str(&string.text);
                return Some(());
            }
            Object::Decimal(value) => {
                output.push_str(&value.format());
                return Some(());
            }
            Object::Closure(closure) => {
                let function = program.functions.get(closure.function)?;
                if let Some(name) = function.name {
                    write!(output, "<fn {}>", program.strings.get(name)?).ok()?;
                } else {
                    output.push_str("<fn>");
                }
                return Some(());
            }
            _ => {}
        }
        let index = handle_index(value)?;
        if path.active.contains(&index) {
            output.push_str("<cycle>");
            return Some(());
        }
        if path.active.len() >= 64 {
            return None;
        }
        path.active.push(index);
        match object {
            Object::Enum {
                type_index: 0,
                variant: 1,
                fields,
            } => {
                output.push_str("some(");
                self.write_value_at(program, fields.first()?, output, path)?;
                output.push(')');
            }
            Object::Enum {
                type_index: 2,
                variant,
                fields,
            } if program.minor >= 4 => {
                let name = RUNTIME_ERROR_VARIANTS.get(*variant)?;
                write!(output, "RuntimeError.{name} {{ message: ").ok()?;
                self.write_value_at(program, fields.first()?, output, path)?;
                output.push_str(" }");
            }
            Object::Struct { type_index, fields } => {
                let TypeBody::Struct(names) = &program.declared_type(*type_index)?.body else {
                    return None;
                };
                output.push_str(display_type(type_name));
                self.write_fields(program, names, fields, output, path)?;
            }
            Object::Enum {
                type_index,
                variant,
                fields,
            } => {
                let TypeBody::Enum(variants) = &program.declared_type(*type_index)?.body else {
                    return None;
                };
                let (name, names) = variants.get(*variant)?;
                let name = program.strings.get(*name)?;
                if type_name == "Option" && name == "some" {
                    output.push_str("some(");
                    let index = names.iter().position(|name| {
                        program
                            .strings
                            .get(*name)
                            .is_some_and(|name| name == "value")
                    })?;
                    self.write_value_at(program, fields.get(index)?, output, path)?;
                    output.push(')');
                } else {
                    write!(output, "{}.{name}", display_type(type_name)).ok()?;
                    if !fields.is_empty() {
                        self.write_fields(program, names, fields, output, path)?;
                    }
                }
            }
            Object::Vector(items) => {
                output.push('[');
                for (index, item) in items.iter().enumerate() {
                    if index != 0 {
                        output.push_str(", ");
                    }
                    self.write_value_at(program, item, output, path)?;
                }
                output.push(']');
            }
            Object::Map(pairs) => {
                output.push('[');
                if pairs.is_empty() {
                    output.push(':');
                }
                for (index, (key, value)) in pairs.iter().enumerate() {
                    if index != 0 {
                        output.push_str(", ");
                    }
                    self.write_value_at(program, key, output, path)?;
                    output.push_str(": ");
                    self.write_value_at(program, value, output, path)?;
                }
                output.push(']');
            }
            _ => return None,
        }
        path.active.pop();
        (output.len() - path.start <= 1 << 20).then_some(())
    }

    fn write_fields(
        &self,
        program: &Program,
        names: &[usize],
        fields: &[ScalarValue],
        output: &mut String,
        path: &mut DisplayPath,
    ) -> Option<()> {
        output.push_str(" { ");
        for (index, (&name, field)) in names.iter().zip(fields).enumerate() {
            if index != 0 {
                output.push_str(", ");
            }
            output.push_str(program.strings.get(name)?);
            output.push_str(": ");
            self.write_value_at(program, field, output, path)?;
        }
        output.push_str(" }");
        Some(())
    }

    pub(crate) fn vector_join(
        &mut self,
        program: &Program,
        recv: Scalar,
        separator: Option<&ScalarValue>,
        roots: impl IntoIterator<Item = Scalar>,
    ) -> Option<ScalarValue> {
        let separator = match separator {
            Some(value) => self.string(value.small()?)?.to_owned(),
            None => String::new(),
        };
        let Object::Vector(items) = self.object(recv)? else {
            return None;
        };
        let items = items.clone();
        let mut output = String::new();
        for (index, item) in items.iter().enumerate() {
            if index != 0 {
                output.push_str(&separator);
            }
            self.write_value(program, item, &mut output)?;
        }
        let value = self.allocate_string(&output, roots)?;
        Some(ScalarValue::Small(value))
    }

    pub(crate) fn string_method(
        &mut self,
        program: &Program,
        recv: Scalar,
        name: &str,
        args: &[ScalarValue],
        roots: impl IntoIterator<Item = Scalar>,
    ) -> Option<ScalarValue> {
        let text = self.string(recv)?.to_owned();
        if name == "lines" && args.is_empty() {
            let parts = text.lines().map(str::to_owned).collect::<Vec<_>>();
            let mut roots: Vec<Scalar> = roots.into_iter().collect();
            let mut values = Vec::with_capacity(parts.len());
            for part in parts {
                let value = self.allocate_string(&part, roots.iter().copied())?;
                roots.push(value);
                values.push(ScalarValue::Small(value));
            }
            let vector = self.allocate_vector(values, roots.iter().copied())?;
            return Some(ScalarValue::Small(vector));
        }
        if let ("split", [separator, limit]) = (name, args) {
            let max = if separator.small()?.tag == Scalar::NONE.tag
                && separator.small()?.payload == Scalar::NONE.payload
            {
                None
            } else {
                let limit_value = limit.small()?;
                if limit_value.tag == Scalar::NONE.tag
                    && limit_value.payload == Scalar::NONE.payload
                {
                    None
                } else {
                    let limit = limit.number()?;
                    if !limit.is_integer() {
                        return None;
                    }
                    Some(usize::try_from(limit.to_i64()?).ok()?)
                }
            };
            let parts = if separator.small()?.tag == Scalar::NONE.tag
                && separator.small()?.payload == Scalar::NONE.payload
            {
                let chars: Vec<char> = text.chars().collect();
                let mut parts = Vec::new();
                let mut index = 0;
                loop {
                    while index < chars.len() && chars[index].is_whitespace() {
                        index += 1;
                    }
                    if index == chars.len() {
                        break;
                    }
                    if max == Some(parts.len()) {
                        parts.push(chars[index..].iter().collect::<String>());
                        break;
                    }
                    let start = index;
                    while index < chars.len() && !chars[index].is_whitespace() {
                        index += 1;
                    }
                    parts.push(chars[start..index].iter().collect());
                }
                parts
            } else {
                let separator = self.string(separator.small()?)?;
                if separator.is_empty() {
                    return None;
                }
                match max {
                    None => text.split(separator).map(str::to_owned).collect(),
                    Some(max) => text
                        .splitn(max.checked_add(1)?, separator)
                        .map(str::to_owned)
                        .collect(),
                }
            };
            let mut roots: Vec<Scalar> = roots.into_iter().collect();
            let mut values = Vec::with_capacity(parts.len());
            for part in parts {
                let value = self.allocate_string(&part, roots.iter().copied())?;
                roots.push(value);
                values.push(ScalarValue::Small(value));
            }
            let vector = self.allocate_vector(values, roots.iter().copied())?;
            return Some(ScalarValue::Small(vector));
        }
        if let ("index_of", [part]) = (name, args) {
            let part = self.string(part.small()?)?;
            if let Some(byte_position) = text.find(part) {
                let position = i64::try_from(text[..byte_position].chars().count()).ok()?;
                let value = self.allocate_enum(
                    program,
                    0,
                    1,
                    vec![ScalarValue::Small(Scalar {
                        payload: position,
                        tag: Scalar::NUMBER_TAG,
                    })],
                    roots,
                )?;
                return Some(ScalarValue::Small(value));
            }
            return Some(ScalarValue::Small(Scalar::NONE));
        }
        let output = match (name, args) {
            ("repeat", [count]) => {
                let count = count.number()?;
                if !count.is_integer() {
                    return None;
                }
                let count = usize::try_from(count.to_i64()?).ok()?;
                let capacity = text.len().checked_mul(count)?;
                let mut output = String::new();
                output.try_reserve_exact(capacity).ok()?;
                for _ in 0..count {
                    output.push_str(&text);
                }
                output
            }
            ("char_at", [index]) => {
                let index = index.number()?;
                if !index.is_integer() {
                    return None;
                }
                let position = usize::try_from(index.to_i64()?).ok()?;
                text.chars().nth(position)?.to_string()
            }
            ("replace" | "replace_all", [from, to]) => {
                let from = self.string(from.small()?)?.to_owned();
                let to = self.string(to.small()?)?.to_owned();
                if name == "replace" {
                    text.replacen(&from, &to, 1)
                } else {
                    text.replace(&from, &to)
                }
            }
            ("parse_number", []) => {
                let text = text.trim();
                if is_number_text(text) {
                    return Some(
                        Decimal::parse(text)
                            .map_or(ScalarValue::Small(Scalar::NONE), ScalarValue::from_number),
                    );
                }
                return Some(ScalarValue::Small(Scalar::NONE));
            }
            ("pad_start", [width, fill]) | ("pad_end", [width, fill]) => {
                let width = width.number()?;
                if !width.is_integer() {
                    return None;
                }
                let width = usize::try_from(width.to_i64()?).ok()?;
                let fill = self.string(fill.small()?)?.to_owned();
                if fill.is_empty() {
                    return None;
                }
                let missing = width.saturating_sub(text.chars().count());
                let padding: String = fill.chars().cycle().take(missing).collect();
                if name == "pad_start" {
                    format!("{padding}{text}")
                } else {
                    format!("{text}{padding}")
                }
            }
            ("to_upper", []) => text.chars().flat_map(char::to_uppercase).collect(),
            ("to_lower", []) => text.chars().flat_map(char::to_lowercase).collect(),
            ("trim", []) => text.trim().to_owned(),
            ("trim_start", []) => text.trim_start().to_owned(),
            ("trim_end", []) => text.trim_end().to_owned(),
            _ => return None,
        };
        self.allocate_string(&output, roots).map(ScalarValue::Small)
    }

    pub(crate) fn vector_push(&mut self, recv: Scalar, value: ScalarValue) -> Option<()> {
        let Object::Vector(items) = self.objects.get_mut(handle_index(recv)?)?.as_mut()? else {
            return None;
        };
        items.push(value);
        Some(())
    }

    pub(crate) fn vector_push_start(&mut self, recv: Scalar, value: ScalarValue) -> Option<()> {
        let Object::Vector(items) = self.objects.get_mut(handle_index(recv)?)?.as_mut()? else {
            return None;
        };
        items.insert(0, value);
        Some(())
    }

    pub(crate) fn vector_pop(&mut self, recv: Scalar, start: bool) -> Option<ScalarValue> {
        let Object::Vector(items) = self.objects.get_mut(handle_index(recv)?)?.as_mut()? else {
            return None;
        };
        Some(if start {
            if items.is_empty() {
                ScalarValue::Small(Scalar::NONE)
            } else {
                items.remove(0)
            }
        } else {
            items.pop().unwrap_or(ScalarValue::Small(Scalar::NONE))
        })
    }

    pub(crate) fn map_has(&self, recv: Scalar, key: &ScalarValue) -> Option<bool> {
        if !valid_map_key(key, self) {
            return None;
        }
        let Object::Map(pairs) = self.object(recv)? else {
            return None;
        };
        Some(
            pairs
                .iter()
                .any(|(candidate, _)| map_key_equal(candidate, key, self)),
        )
    }

    pub(crate) fn map_remove(&mut self, recv: Scalar, key: &ScalarValue) -> Option<ScalarValue> {
        if !valid_map_key(key, self) {
            return None;
        }
        let position = match self.object(recv)? {
            Object::Map(pairs) => pairs
                .iter()
                .position(|(candidate, _)| map_key_equal(candidate, key, self)),
            _ => return None,
        };
        let index = handle_index(recv)?;
        let Object::Map(pairs) = self.objects.get_mut(index)?.as_mut()? else {
            return None;
        };
        Some(
            position.map_or(ScalarValue::Small(Scalar::NONE), |position| {
                pairs.remove(position).1
            }),
        )
    }

    pub(crate) fn map_keys(
        &mut self,
        recv: Scalar,
        roots: impl IntoIterator<Item = Scalar>,
    ) -> Option<Scalar> {
        let keys = match self.object(recv)? {
            Object::Map(pairs) => pairs.iter().map(|(key, _)| key.clone()).collect(),
            _ => return None,
        };
        self.allocate_vector(keys, roots)
    }

    pub(crate) fn map_values(
        &mut self,
        recv: Scalar,
        roots: impl IntoIterator<Item = Scalar>,
    ) -> Option<Scalar> {
        let values = match self.object(recv)? {
            Object::Map(pairs) => pairs.iter().map(|(_, value)| value.clone()).collect(),
            _ => return None,
        };
        self.allocate_vector(values, roots)
    }

    pub(crate) fn collection_copy(
        &mut self,
        recv: Scalar,
        roots: impl IntoIterator<Item = Scalar>,
    ) -> Option<Scalar> {
        let object = match self.object(recv)? {
            Object::Vector(items) => Object::Vector(items.clone()),
            Object::Map(pairs) => Object::Map(pairs.clone()),
            _ => return None,
        };
        self.allocate(object, roots)
    }

    fn field_index(&self, program: &Program, value: Scalar, key: &str) -> Option<usize> {
        let names = match self.object(value)? {
            Object::Enum {
                type_index: 0,
                variant: 1,
                ..
            } => return (key == "value").then_some(0),
            Object::Enum { type_index: 2, .. } if program.minor >= 4 => {
                return (key == "message").then_some(0);
            }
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
            _ => return None,
        };
        names
            .iter()
            .position(|index| program.strings.get(*index).is_some_and(|name| name == key))
    }

    pub(crate) fn get_field(
        &self,
        program: &Program,
        recv: Scalar,
        name: usize,
    ) -> Option<ScalarValue> {
        self.named_field(program, recv, program.strings.get(name)?)
    }

    pub(crate) fn named_field(
        &self,
        program: &Program,
        recv: Scalar,
        name: &str,
    ) -> Option<ScalarValue> {
        let index = self.field_index(program, recv, name)?;
        let fields = match self.object(recv)? {
            Object::Struct { fields, .. } | Object::Enum { fields, .. } => fields,
            _ => return None,
        };
        fields.get(index).cloned()
    }

    pub(crate) fn set_field(
        &mut self,
        program: &Program,
        recv: Scalar,
        name: usize,
        value: ScalarValue,
    ) -> Option<()> {
        let index = self.field_index(program, recv, program.strings.get(name)?)?;
        let fields = match self.objects.get_mut(handle_index(recv)?)?.as_mut()? {
            Object::Struct { fields, .. } | Object::Enum { fields, .. } => fields,
            _ => return None,
        };
        *fields.get_mut(index)? = value;
        Some(())
    }

    pub(crate) fn field_fault(
        &self,
        program: &Program,
        recv: &ScalarValue,
        name: usize,
        pc: usize,
    ) -> Option<RuntimeFault> {
        let field = program.strings.get(name)?;
        let type_name = self.dispatch_type(program, recv)?;
        let is_record = recv.small().is_some_and(|value| {
            value.tag == Scalar::NONE.tag
                || matches!(
                    self.object(value),
                    Some(Object::Struct { .. } | Object::Enum { .. })
                )
        });
        let message = if is_record {
            format!("'{type_name}' has no field '{field}'")
        } else {
            format!("Tried to access field '{field}' on a non-struct value ({type_name})")
        };
        Some(RuntimeFault { pc, message })
    }

    pub(crate) fn index(
        &mut self,
        program: &Program,
        recv: Scalar,
        key: &ScalarValue,
        pc: usize,
        roots: impl IntoIterator<Item = Scalar>,
    ) -> Execution<ScalarValue> {
        let object = self.object(recv)?;
        let none = ScalarValue::Small(Scalar::NONE);
        let (length, label) = match object {
            Object::String(string) => (string.char_count(), "String"),
            Object::Vector(items) => (items.len(), "Vector"),
            Object::Map(pairs) => {
                if !valid_map_key(key, self) {
                    return Some(Err(self.map_key_fault(program, key, pc)?));
                }
                let value = pairs
                    .iter()
                    .rev()
                    .find(|(candidate, _)| map_key_equal(candidate, key, self))
                    .map(|(_, value)| value.clone())
                    .unwrap_or(none);
                return Some(Ok(value));
            }
            _ => return None,
        };
        let slice = self.range_handle(program, key);
        let range = if let Some(slice) = slice {
            match self.slice_bounds(program, slice, length) {
                Ok(range) => range,
                Err(bound) => {
                    let shown = match bound.number() {
                        Some(number) => number.format(),
                        None => self.dispatch_type(program, &bound)?.to_owned(),
                    };
                    let message =
                        format!("{label} slice bounds must be integer Numbers, got {shown}");
                    return Some(Err(RuntimeFault { pc, message }));
                }
            }
        } else {
            match sequence_index(length, key) {
                Some(Some(index)) => index..index + 1,
                Some(None) => return Some(Ok(none)),
                None => {
                    let type_name = self.dispatch_type(program, key)?;
                    let message = format!("{label} index must be a Number, got {type_name}");
                    return Some(Err(RuntimeFault { pc, message }));
                }
            }
        };
        let value = match object {
            Object::String(string) => {
                let text: String = string
                    .text
                    .chars()
                    .skip(range.start)
                    .take(range.len())
                    .collect();
                ScalarValue::Small(self.allocate_string(&text, roots)?)
            }
            Object::Vector(items) if slice.is_some() => {
                let slice = items[range].to_vec();
                ScalarValue::Small(self.allocate_vector(slice, roots)?)
            }
            Object::Vector(items) => items[range.start].clone(),
            _ => return None,
        };
        Some(Ok(value))
    }

    pub(crate) fn index_assign(
        &mut self,
        recv: Scalar,
        key: ScalarValue,
        value: ScalarValue,
    ) -> Option<()> {
        let index = handle_index(recv)?;
        let map_position = match self.object(recv)? {
            Object::Map(pairs) if valid_map_key(&key, self) => Some(
                pairs
                    .iter()
                    .position(|(candidate, _)| map_key_equal(candidate, &key, self)),
            ),
            Object::Map(_) => return None,
            Object::Vector(items) => Some(sequence_index(items.len(), &key)?),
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

    pub(crate) fn map_key_fault(
        &self,
        program: &Program,
        key: &ScalarValue,
        pc: usize,
    ) -> Option<RuntimeFault> {
        let type_name = self.dispatch_type(program, key)?;
        let message = format!("Map keys must be a String, Number, or Bool, got {type_name}");
        Some(RuntimeFault { pc, message })
    }

    fn range_handle(&self, program: &Program, key: &ScalarValue) -> Option<Scalar> {
        let handle = key.small()?;
        if matches!(self.object(handle), Some(Object::Struct { .. }))
            && matches!(
                self.dispatch_type(program, key),
                Some("Range" | "FromRange" | "ToRange")
            )
        {
            return Some(handle);
        }
        None
    }

    fn slice_bounds(
        &self,
        program: &Program,
        slice: Scalar,
        length: usize,
    ) -> Result<Range<usize>, ScalarValue> {
        let bound = |name, default, inclusive| {
            let Some(value) = self.named_field(program, slice, name) else {
                return Ok(default);
            };
            value
                .number()
                .and_then(|number| number.slice_bound(length, inclusive))
                .ok_or(value)
        };
        let inclusive = matches!(
            self.named_field(program, slice, "inclusive"),
            Some(ScalarValue::Small(value)) if value.tag == Scalar::BOOL_TAG && value.payload == 1
        );
        let start = bound("start", 0, false)?;
        let stop = bound("end", length, inclusive)?;
        Ok(start..stop.max(start))
    }

    pub(crate) fn index_assign_fault(
        &self,
        program: &Program,
        recv: Scalar,
        key: &ScalarValue,
        pc: usize,
    ) -> Option<RuntimeFault> {
        let items = match self.object(recv)? {
            Object::Map(_) if !valid_map_key(key, self) => {
                return self.map_key_fault(program, key, pc);
            }
            Object::Vector(items) => items,
            _ => return None,
        };
        let message = if self.range_handle(program, key).is_some() {
            "Can't assign to a Vector slice (v[a..b] = ...); assign items one at a time".to_owned()
        } else if let Some(number) = key.number() {
            if sequence_index(items.len(), key)?.is_some() {
                return None;
            }
            format!(
                "Vector index {} is out of range for a Vector of length {} (use push to add items)",
                number.format(),
                items.len(),
            )
        } else {
            let type_name = self.dispatch_type(program, key)?;
            format!("Vector index must be a Number, got {type_name}")
        };
        Some(RuntimeFault { pc, message })
    }

    pub(crate) fn matches_struct(
        &self,
        program: &Program,
        recv: &ScalarValue,
        type_index: usize,
    ) -> Option<bool> {
        let Some(Object::Struct {
            type_index: actual, ..
        }) = recv.small().and_then(|recv| self.object(recv))
        else {
            return Some(false);
        };
        Some(
            program.strings.get(program.declared_type(*actual)?.name)?
                == program
                    .strings
                    .get(program.declared_type(type_index)?.name)?,
        )
    }

    pub(crate) fn matches_enum(
        &self,
        program: &Program,
        recv: &ScalarValue,
        type_index: usize,
        variant: usize,
    ) -> Option<bool> {
        let target = enum_variant_name(program, type_index, variant)?;
        let Some(recv) = recv.small() else {
            return Some(false);
        };
        if recv.tag == Scalar::NONE.tag && recv.payload == Scalar::NONE.payload {
            return Some(target == ("Option", "none"));
        }
        let Some(Object::Enum {
            type_index,
            variant,
            ..
        }) = self.object(recv)
        else {
            return Some(false);
        };
        Some(enum_variant_name(program, *type_index, *variant)? == target)
    }

    pub(crate) fn matches_type(
        &self,
        program: &Program,
        recv: &ScalarValue,
        type_index: usize,
    ) -> Option<bool> {
        if program
            .declared_type(type_index)
            .is_some_and(|ty| matches!(ty.body, TypeBody::Struct(_)))
        {
            return self.matches_struct(program, recv, type_index);
        }
        let expected = enum_type_name(program, type_index)?;
        let Some(recv) = recv.small() else {
            return Some(false);
        };
        if recv.tag == Scalar::NONE.tag && recv.payload == Scalar::NONE.payload {
            return Some(expected == "Option");
        }
        let Some(Object::Enum {
            type_index: actual, ..
        }) = self.object(recv)
        else {
            return Some(false);
        };
        Some(enum_type_name(program, *actual)? == expected)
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
        for root in roots
            .into_iter()
            .chain(self.suspended.iter().copied())
            .chain(self.methods.roots())
            .chain(self.type_hooks.values().filter_map(ScalarValue::small))
        {
            mark(root, &mut marked, &mut pending);
        }
        while let Some(index) = pending.pop() {
            match &self.objects[index] {
                Some(Object::Struct { fields, .. } | Object::Enum { fields, .. }) => {
                    for edge in fields.iter().filter_map(ScalarValue::small) {
                        mark(edge, &mut marked, &mut pending);
                    }
                }
                Some(Object::Vector(items)) => {
                    for edge in items {
                        if let Some(edge) = edge.small() {
                            mark(edge, &mut marked, &mut pending);
                        }
                    }
                }
                Some(Object::Map(pairs)) => {
                    for (key, value) in pairs {
                        if let Some(key) = key.small() {
                            mark(key, &mut marked, &mut pending);
                        }
                        if let Some(value) = value.small() {
                            mark(value, &mut marked, &mut pending);
                        }
                    }
                }
                Some(Object::Closure(closure)) => {
                    if let Some(parent) = closure.parent {
                        mark(parent, &mut marked, &mut pending);
                    }
                }
                Some(Object::Frame { parent, slots }) => {
                    for edge in parent
                        .iter()
                        .copied()
                        .chain(slots.iter().filter_map(ScalarValue::small))
                    {
                        mark(edge, &mut marked, &mut pending);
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

fn enum_type_name(program: &Program, type_index: usize) -> Option<&str> {
    Some(match type_index {
        0 => "Option",
        1 => "Promise",
        2 if program.minor >= 4 => "RuntimeError",
        _ => program
            .strings
            .get(program.declared_type(type_index)?.name)?,
    })
}

fn type_value_name(program: &Program, kind: u8, index: usize) -> Option<&str> {
    const PRIMITIVE_NAMES: [&str; 9] = [
        "Number", "String", "Bool", "Function", "Vector", "Map", "None", "Type", "Bytes",
    ];
    match kind {
        0 => enum_type_name(program, index),
        1 => PRIMITIVE_NAMES.get(index).copied(),
        _ => None,
    }
}

fn enum_variant_name(program: &Program, type_index: usize, variant: usize) -> Option<(&str, &str)> {
    let name = match type_index {
        0 => *["none", "some"].get(variant)?,
        1 => *["Pending", "Settled", "Failed"].get(variant)?,
        2 if program.minor >= 4 => *RUNTIME_ERROR_VARIANTS.get(variant)?,
        _ => {
            let TypeBody::Enum(variants) = &program.declared_type(type_index)?.body else {
                return None;
            };
            program.strings.get(variants.get(variant)?.0)?
        }
    };
    Some((enum_type_name(program, type_index)?, name))
}

fn display_type(name: &str) -> &str {
    name.strip_prefix("__mah_m")
        .and_then(|name| name.split_once('_'))
        .filter(|(index, source)| {
            !index.is_empty() && !source.is_empty() && index.bytes().all(|b| b.is_ascii_digit())
        })
        .map_or(name, |(_, source)| source)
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

fn sequence_index(len: usize, key: &ScalarValue) -> Option<Option<usize>> {
    let number = key.number()?;
    if !number.is_integer() {
        return Some(None);
    }
    let Some(mut position) = number.to_i64() else {
        return Some(None);
    };
    let length = i64::try_from(len).ok()?;
    if position < 0 {
        position = position.checked_add(length)?;
    }
    Some((position >= 0 && position < length).then_some(position as usize))
}

fn valid_map_key(key: &ScalarValue, heap: &Heap) -> bool {
    if key.number().is_some() {
        return true;
    }
    matches!(key, ScalarValue::Small(value) if value.tag == Scalar::BOOL_TAG
        || (value.tag == Scalar::HANDLE_TAG && heap.string(*value).is_some()))
}

fn map_key_equal(left: &ScalarValue, right: &ScalarValue, heap: &Heap) -> bool {
    if let (Some(left), Some(right)) = (left.number(), right.number()) {
        return left == right;
    }
    match (left, right) {
        (ScalarValue::Small(left), ScalarValue::Small(right)) if left.tag == right.tag => {
            if left.tag == Scalar::HANDLE_TAG {
                heap.string(*left) == heap.string(*right)
            } else if left.tag == Scalar::BOOL_TAG {
                left.payload == right.payload
            } else {
                false
            }
        }
        _ => false,
    }
}

fn is_number_text(text: &str) -> bool {
    let bytes = text.as_bytes();
    let mut index = usize::from(matches!(bytes.first(), Some(b'+' | b'-')));
    let before = index;
    while bytes.get(index).is_some_and(u8::is_ascii_digit) {
        index += 1;
    }
    let integer_digits = index - before;
    let mut fraction_digits = 0;
    if bytes.get(index) == Some(&b'.') {
        index += 1;
        let fraction_start = index;
        while bytes.get(index).is_some_and(u8::is_ascii_digit) {
            index += 1;
        }
        fraction_digits = index - fraction_start;
    }
    if integer_digits == 0 && fraction_digits == 0 {
        return false;
    }
    if matches!(bytes.get(index), Some(b'e' | b'E')) {
        index += 1;
        if matches!(bytes.get(index), Some(b'+' | b'-')) {
            index += 1;
        }
        let exponent_start = index;
        while bytes.get(index).is_some_and(u8::is_ascii_digit) {
            index += 1;
        }
        let exponent_digits = index - exponent_start;
        if !(1..=5).contains(&exponent_digits) {
            return false;
        }
    }
    index == bytes.len()
}
