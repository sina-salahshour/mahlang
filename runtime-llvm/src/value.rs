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
    pub(crate) const UNSET: Self = Self {
        payload: 0,
        tag: crate::abi::UNSET_TAG,
    };
    pub(crate) const BOOL_TAG: u64 = 1;
    pub(crate) const NUMBER_TAG: u64 = 2;
    pub(crate) const HANDLE_TAG: u64 = 3;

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
        Self::from_number(&value)
    }

    fn from_number(value: &Decimal) -> Option<Self> {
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

/// Values used by the local continuation. Only Small values cross the native ABI.
#[derive(Clone)]
pub(crate) enum ScalarValue {
    Small(Scalar),
    Decimal(Decimal),
}

impl ScalarValue {
    pub(crate) fn from_native(value: Scalar, heap: &crate::heap::Heap) -> Self {
        heap.decimal(value)
            .map_or(Self::Small(value), |num| Self::Decimal(num.clone()))
    }

    pub(crate) fn into_native(
        self,
        heap: &mut crate::heap::Heap,
        roots: impl IntoIterator<Item = Scalar>,
    ) -> Option<Scalar> {
        match self {
            Self::Small(value) => Some(value),
            Self::Decimal(value) => heap.allocate_decimal(value, roots),
        }
    }

    pub(crate) fn from_const(value: &Const, strings: &[String]) -> Option<Self> {
        if let Some(value) = Scalar::from_const(value, strings) {
            return Some(Self::Small(value));
        }
        let value = match value {
            Const::Int(groups) => Decimal::from_zigzag_groups(groups),
            Const::Dec(index) => Decimal::parse(strings.get(*index)?)?,
            Const::None | Const::False | Const::True | Const::Str(_) => return None,
        };
        Some(Self::Decimal(value))
    }

    pub(crate) fn from_number(value: Decimal) -> Self {
        Scalar::from_number(&value).map_or_else(|| Self::Decimal(value), Self::Small)
    }

    pub(crate) fn boolean(value: bool) -> Self {
        Self::Small(Scalar::boolean(value))
    }

    pub(crate) fn small(&self) -> Option<Scalar> {
        match self {
            Self::Small(value) => Some(*value),
            Self::Decimal(_) => None,
        }
    }

    pub(crate) fn number(&self) -> Option<Decimal> {
        match self {
            Self::Small(value) if value.tag == Scalar::NUMBER_TAG => {
                Some(Decimal::from_i64(value.payload))
            }
            Self::Decimal(value) => Some(value.clone()),
            _ => None,
        }
    }

    pub(crate) fn truthy(&self, heap: &crate::heap::Heap) -> Option<bool> {
        Some(match self {
            Self::Small(value) if value.tag == Scalar::HANDLE_TAG => heap.truthy(*value)?,
            Self::Small(value) => value.payload != 0,
            Self::Decimal(value) => !value.is_zero(),
        })
    }

    pub(crate) fn write(&self, heap: &crate::heap::Heap, output: &mut String) -> Option<()> {
        let type_name = match self {
            Self::Small(value) if value.tag == Scalar::HANDLE_TAG => "String",
            Self::Small(value) if value.tag == Scalar::BOOL_TAG => "Bool",
            Self::Small(value) if value.tag == Scalar::NONE.tag => "Option",
            _ => "Number",
        };
        if heap.methods.overrides_printable(type_name) {
            return None;
        }
        match self {
            Self::Small(value) if value.tag == Scalar::HANDLE_TAG => {
                output.push_str(heap.string(*value)?);
                Some(())
            }
            Self::Small(value) => value.write(output),
            Self::Decimal(value) => {
                output.push_str(&value.format());
                Some(())
            }
        }
    }
}

pub(crate) fn scalar_roots<'a>(
    frame: &'a [ScalarValue],
    retval: Option<&'a ScalarValue>,
) -> impl Iterator<Item = Scalar> + 'a {
    frame.iter().chain(retval).filter_map(ScalarValue::small)
}
