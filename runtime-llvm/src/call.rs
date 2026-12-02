//! Argument collection and binding for direct LLVM runtime calls.

use mah_vm::decode::{Addr, FunctionDecl, Program, RawInstr};

use crate::heap::Heap;
use crate::value::{Scalar, ScalarValue, scalar_roots};

pub(crate) struct Arguments {
    pub(crate) positional: Vec<ScalarValue>,
    keywords: Vec<(String, ScalarValue)>,
}

impl Arguments {
    pub(crate) fn read(
        program: &Program,
        instruction: &RawInstr,
        heap: &Heap,
        read: impl Fn(Addr) -> Option<ScalarValue>,
    ) -> Option<(ScalarValue, Self)> {
        let (callee, args, names) = match instruction {
            RawInstr::Call { callee, args } => (callee, args, &[][..]),
            RawInstr::CallKw {
                callee,
                args,
                kwnames,
            } => (callee, args, kwnames.as_slice()),
            RawInstr::CallSpread {
                callee,
                args,
                kwargs,
            } => {
                let (positional, keywords) =
                    heap.spread_arguments(read(*args)?.small()?, read(*kwargs)?.small()?)?;
                return Some((
                    read(*callee)?,
                    Self {
                        positional,
                        keywords,
                    },
                ));
            }
            _ => return None,
        };
        let split = args.len().checked_sub(names.len())?;
        let positional = args[..split]
            .iter()
            .map(|&addr| read(addr))
            .collect::<Option<_>>()?;
        let keywords = names
            .iter()
            .zip(&args[split..])
            .map(|(&name, &addr)| Some((program.strings.get(name)?.clone(), read(addr)?)))
            .collect::<Option<_>>()?;
        Some((
            read(*callee)?,
            Self {
                positional,
                keywords,
            },
        ))
    }

    pub(crate) fn bind(
        self,
        program: &Program,
        function: &FunctionDecl,
        heap: &mut Heap,
    ) -> Option<Vec<ScalarValue>> {
        let count = usize::try_from(function.param_count).ok()?;
        let Self {
            mut positional,
            keywords,
        } = self;
        if function.rest == 0 && positional.len() == count && keywords.is_empty() {
            return Some(positional);
        }
        let params = function.params.as_deref()?;
        if params.len() != count {
            return None;
        }
        let rest_positional = function.rest & 1 != 0;
        let rest_keywords = function.rest & 2 != 0;
        let ordinary =
            count.checked_sub(usize::from(rest_positional) + usize::from(rest_keywords))?;
        let extras = if positional.len() > ordinary {
            if !rest_positional {
                return None;
            }
            positional.split_off(ordinary)
        } else {
            Vec::new()
        };

        let mut bound: Vec<_> = positional.into_iter().map(Some).collect();
        bound.resize(ordinary, None);
        let mut keyword_extras = Vec::new();
        for (name, value) in keywords {
            let index = params[..ordinary]
                .iter()
                .rposition(|(id, _)| program.strings.get(*id) == Some(&name));
            if let Some(index) = index {
                if bound[index].replace(value).is_some() {
                    return None;
                }
            } else if rest_keywords && !keyword_extras.iter().any(|(key, _)| key == &name) {
                keyword_extras.push((name, value));
            } else {
                return None;
            }
        }

        let mut frame = bound
            .into_iter()
            .zip(params)
            .map(|(value, (_, default))| {
                value.or_else(|| default.then_some(ScalarValue::Small(Scalar::UNSET)))
            })
            .collect::<Option<Vec<_>>>()?;
        if rest_positional {
            let rest = heap.allocate_vector(extras, scalar_roots(&frame, None))?;
            frame.push(ScalarValue::Small(rest));
        }
        if rest_keywords {
            let mut roots: Vec<_> = scalar_roots(&frame, None).collect();
            let mut pairs = Vec::with_capacity(keyword_extras.len());
            for (name, value) in keyword_extras {
                let key = heap.allocate_string(&name, roots.iter().copied())?;
                roots.push(key);
                pairs.push((ScalarValue::Small(key), value));
            }
            let rest = heap.allocate_map(pairs, roots)?;
            frame.push(ScalarValue::Small(rest));
        }
        Some(frame)
    }
}
