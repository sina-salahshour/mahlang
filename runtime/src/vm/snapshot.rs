//! Selective snapshots for jobs that operate entirely on scalar values.

use std::collections::{BTreeSet, HashSet};

use crate::decode::{Addr, HandlerEntry};

use super::link::{LinkedInstr, NativeFn};
use super::thread::{SendGraph, SendNode, SendValue, Snapshot};
use super::value::{ClosureData, Value};

pub(super) struct ScalarJobPlan {
    captures: Vec<Addr>,
}

fn is_scalar(value: &Value) -> bool {
    matches!(
        value,
        Value::None | Value::Absent | Value::Bool(_) | Value::Number(_)
    )
}

fn copy_scalar(value: &Value) -> Option<SendValue> {
    Some(match value {
        Value::None => SendValue::None,
        Value::Absent => SendValue::Absent,
        Value::Bool(value) => SendValue::Bool(*value),
        Value::Number(value) => SendValue::Number(value.to_send()),
        _ => return None,
    })
}

impl ScalarJobPlan {
    /// Record every reachable nonlocal read and write. The allowed
    /// instructions preserve the scalar domain and never call user code.
    /// In particular ADD reaches Printable only when a String is present.
    pub(super) fn analyze(
        code: &[LinkedInstr],
        handlers: &[HandlerEntry],
        entry: usize,
    ) -> Option<Self> {
        let mut captures = BTreeSet::new();
        let mut seen = HashSet::new();
        let mut todo = vec![entry];
        let mut record = |addr: Addr| {
            if addr.0 != 0 {
                captures.insert(addr);
            }
        };
        while let Some(pc) = todo.pop() {
            if !seen.insert(pc) {
                continue;
            }
            // An error in this frame could otherwise enter unanalyzed code.
            if handlers
                .iter()
                .any(|handler| (handler.start..handler.end).contains(&pc))
            {
                return None;
            }
            match code.get(pc)? {
                LinkedInstr::Halt => continue,
                LinkedInstr::Ret { value } => {
                    record(*value);
                    continue;
                }
                LinkedInstr::Jmp { target } => {
                    todo.push(*target);
                    continue;
                }
                LinkedInstr::Jmpf { cond, target }
                | LinkedInstr::Jmpset {
                    param: cond,
                    target,
                } => {
                    record(*cond);
                    todo.push(*target);
                }
                LinkedInstr::Move { src, dest }
                | LinkedInstr::Neg { a: src, dest }
                | LinkedInstr::Not { a: src, dest } => {
                    record(*src);
                    record(*dest);
                }
                LinkedInstr::Loadk { value, dest } if is_scalar(value) => record(*dest),
                LinkedInstr::BinOp { a, b, dest, .. } => {
                    record(*a);
                    record(*b);
                    record(*dest);
                }
                LinkedInstr::CompareBranch {
                    a, b, dest, target, ..
                } => {
                    record(*a);
                    record(*b);
                    record(*dest);
                    todo.push(*target);
                    todo.push(pc + 2);
                    continue;
                }
                LinkedInstr::Native {
                    native: NativeFn::TimeMonotonicMs,
                    args,
                    dest,
                    ..
                } if args.is_empty() => {
                    if let Some(dest) = dest {
                        record(*dest);
                    }
                }
                _ => return None,
            }
            todo.push(pc + 1);
        }
        Some(Self {
            captures: captures.into_iter().collect(),
        })
    }

    /// The copied chain preserves address depths and slot indices. Only
    /// scalar arguments and captures may enter the worker. A non-scalar
    /// root or an invalid address sends the job through the full copier.
    pub(super) fn snapshot(&self, closure: &ClosureData, values: &[Value]) -> Option<Snapshot> {
        let args = values.iter().map(copy_scalar).collect::<Option<Vec<_>>>()?;
        let mut nodes = vec![SendNode::Closure {
            func: closure.func.index,
            identity: closure.identity.get(),
            frame: 1,
        }];
        let last_depth = self.captures.last().map_or(1, |&(depth, _)| depth);
        let mut captures = self.captures.iter().peekable();
        let mut frame = Some(closure.defining_frame.clone());
        for depth in 1..=last_depth {
            let current = frame?;
            let current = current.borrow();
            let mut slots = Vec::new();
            while let Some(&&(capture_depth, slot)) = captures.peek() {
                if capture_depth != depth {
                    break;
                }
                let slot = usize::try_from(slot).ok()?;
                let value = copy_scalar(current.slots.get(slot)?)?;
                slots.resize(slot, SendValue::None);
                slots.push(value);
                captures.next();
            }
            let parent = (depth < last_depth).then_some(nodes.len() + 1);
            nodes.push(SendNode::Frame { slots, parent });
            frame = current.static_parent.clone();
        }
        Some(Snapshot {
            graph: SendGraph { nodes },
            callee: SendValue::Ref(0),
            args,
            methods: Vec::new(),
            decorators: Vec::new(),
            hook_types: Vec::new(),
            hook_params: Vec::new(),
            fn_items: false,
            env: Default::default(),
        })
    }
}

#[cfg(test)]
mod tests {
    use std::cell::Cell;
    use std::rc::Rc;

    use crate::decimal::Decimal;

    use super::super::value::{new_frame, FunctionInfo};
    use super::*;

    #[test]
    fn snapshot_keeps_nonlocal_addresses_and_skips_unread_values() {
        let code = [
            LinkedInstr::Move {
                src: (2, 1),
                dest: (1, 0),
            },
            LinkedInstr::Ret { value: (1, 0) },
        ];
        let plan = ScalarJobPlan::analyze(&code, &[], 0).unwrap();
        let global = new_frame(4, None);
        global.borrow_mut().slots[0] = Value::string("unread");
        global.borrow_mut().slots[1] = Value::Number(Decimal::from_i64(13));
        global.borrow_mut().slots[3] = Value::string("unread");
        let local = new_frame(3, Some(global.clone()));
        local.borrow_mut().slots[2] = Value::string("unread");
        let closure = ClosureData {
            func: Rc::new(FunctionInfo {
                index: 1,
                entry: 0,
                slot_count: 0,
                param_count: 0,
                name: None,
                params: None,
                keyword_slots: Default::default(),
                scalar_job: Default::default(),
                rest: 0,
            }),
            defining_frame: local,
            identity: Cell::new(1),
        };
        let snapshot = plan.snapshot(&closure, &[]).unwrap();
        let [SendNode::Closure { frame: 1, .. }, SendNode::Frame {
            slots: local,
            parent: Some(2),
        }, SendNode::Frame {
            slots: global_slots,
            parent: None,
        }] = snapshot.graph.nodes.as_slice()
        else {
            panic!("expected the original two frame depths");
        };
        assert!(matches!(local.as_slice(), [SendValue::None]));
        assert!(matches!(
            global_slots.as_slice(),
            [SendValue::None, SendValue::Number(_)]
        ));
        global.borrow_mut().slots[1] = Value::string("now reachable");
        assert!(plan.snapshot(&closure, &[]).is_none());
    }

    #[test]
    fn branch_analysis_checks_both_successors_and_covered_errors() {
        let code = [
            LinkedInstr::Jmpf {
                cond: (0, 0),
                target: 2,
            },
            LinkedInstr::Ret { value: (0, 0) },
            LinkedInstr::Call {
                callee: (0, 0),
                args: Vec::new(),
            },
            LinkedInstr::Halt,
        ];
        assert!(ScalarJobPlan::analyze(&code, &[], 0).is_none());
        assert!(ScalarJobPlan::analyze(&code, &[], 1).is_some());
        let handler = HandlerEntry {
            start: 1,
            end: 2,
            handler: 2,
            slot: 0,
        };
        assert!(ScalarJobPlan::analyze(&code, &[handler], 1).is_none());
    }
}
