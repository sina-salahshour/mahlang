use mah_vm::decimal::Decimal;
use mah_vm::decode::Const;

/// Only scalar payloads cross the JIT ABI. Managed references will stay in
/// runtime-owned state and use a separate handle/root ABI.
#[repr(C)]
#[derive(Clone, Copy)]
pub(crate) struct Scalar {
    pub(crate) payload: i64,
    pub(crate) tag: u64,
}

impl Scalar {
    pub(crate) const NONE: Self = Self { payload: 0, tag: 0 };
    pub(crate) const BOOL_TAG: u64 = 1;
    const NUMBER_TAG: u64 = 2;

    pub(crate) fn boolean(value: bool) -> Self {
        Self {
            payload: i64::from(value),
            tag: Self::BOOL_TAG,
        }
    }

    pub(crate) fn from_const(value: &Const, strings: &[String]) -> Option<Self> {
        let value = match value {
            Const::None => return Some(Self::NONE),
            Const::False => return Some(Self::boolean(false)),
            Const::True => return Some(Self::boolean(true)),
            Const::Str(_) => return None,
            Const::Int(groups) => Decimal::from_zigzag_groups(groups),
            Const::Dec(index) => Decimal::parse(strings.get(*index)?)?,
        };
        // to_i64 truncates and can align very large exponents. Check
        // integrality and use a cheap magnitude screen before conversion.
        if !value.is_integer() || value.to_f64().abs() > i64::MIN.unsigned_abs() as f64 {
            return None;
        }
        Some(Self {
            payload: value.to_i64()?,
            tag: Self::NUMBER_TAG,
        })
    }

    pub(crate) fn write(self, output: &mut String) -> Option<()> {
        use std::fmt::Write as _;
        match self.tag {
            0 => output.push_str("none"),
            Self::BOOL_TAG => output.push_str(if self.payload != 0 { "true" } else { "false" }),
            Self::NUMBER_TAG => write!(output, "{}", self.payload).ok()?,
            _ => return None,
        }
        Some(())
    }
}
