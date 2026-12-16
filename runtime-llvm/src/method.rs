//! Method registration, dispatch, and built-in runtime operations.

use std::collections::HashMap;

use mah_vm::decimal::Decimal;
use mah_vm::decode::{Addr, Program, RawInstr};

use crate::Execution;
use crate::abi::StringMethod;
use crate::call::Arguments;
use crate::frame::Closure;
use crate::heap::Heap;
use crate::value::{Scalar, ScalarValue};

pub(crate) struct MethodCall<'a> {
    pub(crate) recv: ScalarValue,
    pub(crate) name: &'a str,
    pub(crate) trait_name: Option<&'a str>,
    pub(crate) args: Arguments,
}

impl<'a> MethodCall<'a> {
    pub(crate) fn read(
        program: &'a Program,
        instruction: &RawInstr,
        heap: &Heap,
        read: impl Fn(Addr) -> Option<ScalarValue>,
    ) -> Option<Self> {
        let (recv, name, trait_name, args) = match instruction {
            RawInstr::CallMethod {
                recv,
                name,
                args,
                trait_,
            } => (
                recv,
                name,
                trait_,
                Arguments::from_flat(program, args, &[], &read)?,
            ),
            RawInstr::CallMethodKw {
                recv,
                name,
                args,
                kwnames,
                trait_,
            } => (
                recv,
                name,
                trait_,
                Arguments::from_flat(program, args, kwnames, &read)?,
            ),
            RawInstr::CallMethodSpread {
                recv,
                name,
                args,
                kwargs,
                trait_,
            } => (
                recv,
                name,
                trait_,
                Arguments::from_spread(heap, read(*args)?, read(*kwargs)?)?,
            ),
            _ => return None,
        };
        Some(Self {
            recv: read(*recv)?,
            name: program.strings.get(*name)?,
            trait_name: trait_name.and_then(|id| program.strings.get(id).map(String::as_str)),
            args,
        })
    }
}

#[derive(Clone, Copy)]
pub(crate) enum Target {
    Registered(Closure, bool),
    Native(Option<&'static str>),
}

#[derive(Default)]
struct Entry {
    inherent: Option<Target>,
    traits: HashMap<String, Target>,
}

#[derive(Default)]
pub(crate) struct MethodRegistry {
    keys: HashMap<String, HashMap<String, Entry>>,
    function_items: bool,
}

impl MethodRegistry {
    pub(crate) fn implements_error(&self, type_name: &str) -> bool {
        type_name == "RuntimeError"
            || self
                .pick(type_name, "message", Some("Error"))
                .flatten()
                .is_some()
    }

    pub(crate) fn overrides_printable(&self, type_name: &str) -> bool {
        self.keys
            .get(type_name)
            .and_then(|methods| methods.get("to_string"))
            .is_some_and(|entry| entry.traits.contains_key("Printable"))
    }

    pub(crate) fn register(
        &mut self,
        program: &Program,
        instruction: &RawInstr,
        closure: Closure,
    ) -> Option<()> {
        let RawInstr::Defmethod {
            type_name,
            trait_,
            name,
            is_method,
            ..
        } = instruction
        else {
            return None;
        };
        let type_name = program.strings.get(*type_name)?;
        let name = program.strings.get(*name)?;
        let entry = self
            .keys
            .entry(type_name.clone())
            .or_default()
            .entry(name.clone())
            .or_default();
        let target = Target::Registered(closure, *is_method);
        if let Some(trait_index) = trait_ {
            entry
                .traits
                .insert(program.strings.get(*trait_index)?.clone(), target);
        } else {
            entry.inherent = Some(target);
        }
        self.function_items |= type_name.starts_with("fn#");
        Some(())
    }

    pub(crate) fn roots(&self) -> impl Iterator<Item = Scalar> + '_ {
        self.keys
            .values()
            .flat_map(HashMap::values)
            .flat_map(|entry| entry.inherent.iter().chain(entry.traits.values()))
            .filter_map(|target| match target {
                Target::Registered(closure, _) => closure.parent,
                Target::Native(_) => None,
            })
    }

    fn pick(
        &self,
        type_name: &str,
        name: &str,
        trait_name: Option<&str>,
    ) -> Option<Option<Target>> {
        let entry = self
            .keys
            .get(type_name)
            .and_then(|methods| methods.get(name));
        let native = builtin(type_name, name);
        let explicit = |requested: &str| {
            entry
                .and_then(|e| e.traits.get(requested).copied())
                .or_else(|| {
                    native
                        .filter(|qualifier| *qualifier == Some(requested))
                        .map(Target::Native)
                })
        };
        if let Some(trait_name) = trait_name {
            return Some(explicit(trait_name));
        }
        if let Some(target) = entry.and_then(|e| e.inherent) {
            return Some(Some(target));
        }
        if native == Some(None) {
            return Some(Some(Target::Native(None)));
        }
        let native_trait = native
            .flatten()
            .filter(|qualifier| !entry.is_some_and(|e| e.traits.contains_key(*qualifier)))
            .map(|qualifier| Target::Native(Some(qualifier)));
        let mut traits = entry
            .into_iter()
            .flat_map(|e| e.traits.values().copied())
            .chain(native_trait);
        let first = traits.next();
        traits.next().is_none().then_some(first)
    }

    pub(crate) fn resolve(
        &self,
        program: &Program,
        heap: &Heap,
        call: &MethodCall<'_>,
    ) -> Option<Target> {
        let type_name = heap.dispatch_type(program, &call.recv)?;
        let item = if self.function_items && type_name == "Function" {
            let item = heap.closure(call.recv.small()?)?.function;
            self.pick(&format!("fn#{item}"), call.name, call.trait_name)?
        } else {
            None
        };
        let target = match item {
            Some(target) => Some(target),
            None => self.pick(type_name, call.name, call.trait_name)?,
        };
        if call.trait_name.is_none()
            && (target.is_none() || matches!(target, Some(Target::Registered(_, false))))
            && let Some(field) = call
                .recv
                .small()
                .and_then(|recv| heap.named_field(program, recv, call.name))
        {
            return Some(Target::Registered(heap.closure(field.small()?)?, false));
        }
        match target? {
            Target::Registered(_, false) => None,
            target => Some(target),
        }
    }
}

fn builtin(type_name: &str, name: &str) -> Option<Option<&'static str>> {
    match (type_name, name) {
        (
            "String",
            "len" | "char_at" | "to_bytes" | "split" | "trim" | "trim_start" | "trim_end"
            | "pad_start" | "pad_end" | "replace" | "replace_all" | "starts_with" | "ends_with"
            | "contains" | "index_of" | "repeat" | "to_upper" | "to_lower" | "lines"
            | "parse_number",
        )
        | ("Vector", "len" | "join" | "push" | "push_start" | "pop" | "pop_start" | "copy")
        | ("Map", "len" | "keys" | "values" | "has" | "remove" | "copy")
        | ("Function", "arity") => Some(None),
        ("String" | "Vector" | "Map", "index") => Some(Some("Index")),
        ("Vector" | "Map", "index_assign") => Some(Some("IndexAssign")),
        ("Number" | "String" | "Bool" | "Function" | "Option" | "Vector" | "Map", "to_string") => {
            Some(Some("Printable"))
        }
        _ => None,
    }
}

pub(crate) fn call_native(
    program: &Program,
    heap: &mut Heap,
    call: MethodCall<'_>,
    qualifier: Option<&str>,
    pc: usize,
    roots: impl IntoIterator<Item = Scalar>,
) -> Execution<ScalarValue> {
    let recv = call.recv.small()?;
    let args = call.args.into_positional()?;
    let none = ScalarValue::Small(Scalar::NONE);
    Some(Ok(match (qualifier, call.name, args.as_slice()) {
        (None, "len", []) => ScalarValue::from_number(Decimal::from_i64(
            i64::try_from(heap.collection_len(recv)?).ok()?,
        )),
        (None, "arity", []) => {
            let function = heap.closure(recv)?.function;
            let arity = i64::try_from(program.functions.get(function)?.param_count).ok()?;
            ScalarValue::from_number(Decimal::from_i64(arity))
        }
        (None, "push" | "push_start", [value]) => {
            if call.name == "push" {
                heap.vector_push(recv, value.clone())?;
            } else {
                heap.vector_push_start(recv, value.clone())?;
            }
            none
        }
        (None, "pop" | "pop_start", []) => heap.vector_pop(recv, call.name == "pop_start")?,
        (None, "copy", args) if args.len() <= 1 => {
            if let Some(deep) = args.first() {
                if deep.truthy(heap)? {
                    return None;
                }
            }
            ScalarValue::Small(heap.collection_copy(recv, roots)?)
        }
        (None, "has", [key]) => ScalarValue::boolean(heap.map_has(recv, key)?),
        (None, "remove", [key]) => heap.map_remove(recv, key)?,
        (None, "keys", []) => ScalarValue::Small(heap.map_keys(recv, roots)?),
        (None, "values", []) => ScalarValue::Small(heap.map_values(recv, roots)?),
        (None, "join", args) if args.len() <= 1 => {
            heap.vector_join(program, recv, args.first(), roots)?
        }
        (None, method, args) => {
            if let Some(operation) = StringMethod::decode(method) {
                let recv = heap.string_object(recv)?;
                let [arg] = args else {
                    return None;
                };
                operation.evaluate(recv, Some(heap.string(arg.small()?)?))?
            } else {
                heap.string_method(program, recv, method, args, roots)?
            }
        }
        (Some("Index"), "index", [key]) => return heap.index(program, recv, key, pc, roots),
        (Some("IndexAssign"), "index_assign", [key, value]) => {
            if heap
                .index_assign(recv, key.clone(), value.clone())
                .is_none()
            {
                return Some(Err(heap.index_assign_fault(program, recv, key, pc)?));
            }
            none
        }
        (Some("Printable"), "to_string", []) => {
            let mut output = String::new();
            heap.write_value(program, &call.recv, &mut output)?;
            ScalarValue::Small(heap.allocate_string(&output, roots)?)
        }
        _ => return None,
    }))
}
