//! Opt-in experiment for literal vectors and maps. Edges through any
//! untracked object count as external owners, so they can only delay collection.

use std::cell::RefCell;
use std::collections::HashMap;
use std::rc::{Rc, Weak};
use std::time::{Duration, Instant};

use super::value::{MapData, MapRef, Value, VectorRef};

enum Candidate {
    Vector(Weak<RefCell<Vec<Value>>>),
    Map(Weak<RefCell<MapData>>),
}

impl Candidate {
    fn upgrade(&self) -> Option<Value> {
        match self {
            Self::Vector(v) => v.upgrade().map(Value::Vector),
            Self::Map(m) => m.upgrade().map(Value::Map),
        }
    }
}

#[derive(Default)]
pub(super) struct Candidates {
    objects: Vec<Candidate>,
    allocations: usize,
    passes: usize,
    reclaimed: usize,
    longest_pause: Duration,
}

impl Candidates {
    pub fn vector(&mut self, vector: &VectorRef) {
        self.objects.push(Candidate::Vector(Rc::downgrade(vector)));
        self.allocations += 1;
    }

    pub fn map(&mut self, map: &MapRef) {
        self.objects.push(Candidate::Map(Rc::downgrade(map)));
        self.allocations += 1;
    }

    pub fn collect_if_due(&mut self) {
        if self.allocations >= 1024 {
            let start = Instant::now();
            self.allocations = 0;
            self.reclaimed += self.collect();
            self.passes += 1;
            self.longest_pause = self.longest_pause.max(start.elapsed());
        }
    }

    fn collect(&mut self) -> usize {
        let mut nodes = Vec::new();
        self.objects.retain(|candidate| {
            if let Some(value) = candidate.upgrade() {
                nodes.push(value);
                true
            } else {
                false
            }
        });
        let indices: HashMap<_, _> = nodes.iter().enumerate().map(|(i, node)| (identity(node), i)).collect();
        let mut owners: Vec<_> = nodes
            .iter()
            .map(|node| match node {
                // Exclude the temporary strong reference held by `nodes`.
                Value::Vector(v) => Rc::strong_count(v) - 1,
                Value::Map(m) => Rc::strong_count(m) - 1,
                _ => unreachable!(),
            })
            .collect();
        let mut edges = vec![Vec::new(); nodes.len()];
        for (i, node) in nodes.iter().enumerate() {
            let mut visit = |child: &Value| {
                if let Some(&j) = indices.get(&identity(child)) {
                    owners[j] -= 1;
                    edges[i].push(j);
                }
            };
            match node {
                Value::Vector(v) => v.borrow().iter().for_each(visit),
                Value::Map(m) => m.borrow().entries.values().for_each(|(_, value)| visit(value)),
                _ => unreachable!(),
            }
        }
        let mut live = vec![false; nodes.len()];
        let mut pending: Vec<_> = owners
            .iter()
            .enumerate()
            .filter_map(|(i, &n)| (n > 0).then_some(i))
            .collect();
        while let Some(i) = pending.pop() {
            if !live[i] {
                live[i] = true;
                pending.extend(&edges[i]);
            }
        }
        let mut reclaimed = 0;
        for (node, reachable) in nodes.iter().zip(live) {
            if reachable {
                continue;
            }
            match node {
                Value::Vector(v) => v.borrow_mut().clear(),
                Value::Map(m) => {
                    let mut map = m.borrow_mut();
                    map.entries.clear();
                    map.order.clear();
                }
                _ => unreachable!(),
            }
            reclaimed += 1;
        }
        reclaimed
    }
}

fn identity(value: &Value) -> usize {
    match value {
        Value::Vector(v) => Rc::as_ptr(v) as usize,
        Value::Map(m) => Rc::as_ptr(m) as usize,
        _ => 0,
    }
}

impl Drop for Candidates {
    fn drop(&mut self) {
        if std::env::var_os("MAH_CYCLE_STATS").is_some() {
            eprintln!(
                "passes={} reclaimed={} longest_pause_us={}",
                self.passes,
                self.reclaimed,
                self.longest_pause.as_micros()
            );
        }
    }
}

#[cfg(test)]
mod tests {
    use super::super::value::MapKey;
    use super::*;

    #[test]
    fn external_owner_keeps_mutual_cycle_and_duplicate_edges_alive() {
        let mut candidates = Candidates::default();
        let vector = Rc::new(RefCell::new(Vec::new()));
        let map = MapData::new();
        candidates.vector(&vector);
        candidates.map(&map);
        vector
            .borrow_mut()
            .extend([Value::Map(map.clone()), Value::Map(map.clone())]);
        map.borrow_mut()
            .index_assign(MapKey::Bool(true), Value::Bool(true), Value::Vector(vector.clone()));
        let weak = Rc::downgrade(&map);
        drop(map);
        assert_eq!(candidates.collect(), 0);
        assert_eq!(vector.borrow().len(), 2);
        assert_eq!(weak.upgrade().unwrap().borrow().len(), 1);
        drop(vector);
        assert_eq!(candidates.collect(), 2);
        assert!(weak.upgrade().is_none());
        assert_eq!(candidates.collect(), 0);
    }
}
