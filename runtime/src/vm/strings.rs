use std::cell::{OnceCell, RefCell};
use std::fmt;
use std::ops::Deref;
use std::rc::Rc;

const MIN_INDEXED_BYTES: usize = 64;
const CHECKPOINT_STRIDE: usize = 32;

/// Clones of a long String share its lazily computed code-point index.
#[derive(Clone)]
pub struct StringValue {
    text: Rc<str>,
    index: Option<Rc<CharacterIndex>>,
}

#[derive(Default)]
struct CharacterIndex {
    length: OnceCell<usize>,
    // Byte offsets at every stride, excluding the implicit offset zero.
    checkpoints: RefCell<Vec<usize>>,
}

impl StringValue {
    pub fn new(text: Rc<str>) -> Self {
        let index = (text.len() >= MIN_INDEXED_BYTES).then(|| Rc::new(CharacterIndex::default()));
        Self { text, index }
    }

    pub fn as_rc(&self) -> &Rc<str> {
        &self.text
    }

    pub fn char_count(&self) -> usize {
        match &self.index {
            Some(index) => *index.length.get_or_init(|| self.text.chars().count()),
            None => self.text.chars().count(),
        }
    }

    pub fn char_at(&self, position: usize) -> Option<&str> {
        let length = self.char_count();
        if position >= length {
            return None;
        }
        if length == self.text.len() {
            return Some(&self.text[position..position + 1]);
        }

        let (offset, relative) = match &self.index {
            Some(index) => {
                let block = position / CHECKPOINT_STRIDE;
                let offset = index.byte_offset(&self.text, block);
                (offset, position % CHECKPOINT_STRIDE)
            }
            None => (0, position),
        };
        let text = &self.text[offset..];
        let (start, ch) = text.char_indices().nth(relative)?;
        Some(&text[start..start + ch.len_utf8()])
    }
}

impl CharacterIndex {
    fn byte_offset(&self, text: &str, block: usize) -> usize {
        if block == 0 {
            return 0;
        }
        let mut offsets = self.checkpoints.borrow_mut();
        while offsets.len() < block {
            let previous = offsets.last().copied().unwrap_or(0);
            let (delta, _) = text[previous..]
                .char_indices()
                .nth(CHECKPOINT_STRIDE)
                .expect("char_at checked the code-point index");
            offsets.push(previous + delta);
        }
        offsets[block - 1]
    }
}

impl Deref for StringValue {
    type Target = str;

    fn deref(&self) -> &str {
        &self.text
    }
}

impl AsRef<str> for StringValue {
    fn as_ref(&self) -> &str {
        self
    }
}

impl fmt::Display for StringValue {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self)
    }
}

impl PartialEq for StringValue {
    fn eq(&self, other: &Self) -> bool {
        self.text == other.text
    }
}

impl PartialOrd for StringValue {
    fn partial_cmp(&self, other: &Self) -> Option<std::cmp::Ordering> {
        self.text.partial_cmp(&other.text)
    }
}
