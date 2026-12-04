use std::fmt;

use indexmap::IndexMap;
use serde::{
    Deserialize, Deserializer, Serialize, Serializer,
    de::{self, MapAccess, Visitor},
    ser::SerializeMap,
};

use super::AxisValues;

#[derive(Debug, Clone)]
pub(crate) enum AxisValue {
    Leaf(String),
    Branch { value: String, axes: AxisValues },
}

impl AxisValue {
    pub(crate) fn name(&self) -> &str {
        match self {
            Self::Leaf(value) | Self::Branch { value, .. } => value,
        }
    }

    pub(crate) fn children(&self) -> Option<&AxisValues> {
        match self {
            Self::Leaf(_) => None,
            Self::Branch { axes, .. } => Some(axes),
        }
    }
}

impl Serialize for AxisValue {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        match self {
            Self::Leaf(value) => serializer.serialize_str(value),
            Self::Branch { value, axes } => {
                let mut map = serializer.serialize_map(Some(1))?;
                map.serialize_entry(value, axes)?;
                map.end()
            }
        }
    }
}

impl<'de> Deserialize<'de> for AxisValue {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct ValueVisitor;

        impl<'de> Visitor<'de> for ValueVisitor {
            type Value = AxisValue;

            fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
                formatter.write_str(
                    "a string label (quote numeric, boolean, or null labels) or a single-entry branch mapping",
                )
            }

            fn visit_str<E: de::Error>(self, value: &str) -> Result<Self::Value, E> {
                Ok(AxisValue::Leaf(value.to_owned()))
            }

            fn visit_string<E: de::Error>(self, value: String) -> Result<Self::Value, E> {
                Ok(AxisValue::Leaf(value))
            }

            fn visit_map<M: MapAccess<'de>>(self, mut map: M) -> Result<Self::Value, M::Error> {
                let Some((value, axes)) = map.next_entry::<String, AxisValues>()? else {
                    return Err(de::Error::custom("a branch must have exactly one value"));
                };
                if map.next_key::<de::IgnoredAny>()?.is_some() {
                    return Err(de::Error::custom("a branch must have exactly one value"));
                }
                Ok(AxisValue::Branch { value, axes })
            }
        }

        deserializer.deserialize_any(ValueVisitor)
    }
}

impl<'de> Deserialize<'de> for AxisValues {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        struct MatrixVisitor;

        impl<'de> Visitor<'de> for MatrixVisitor {
            type Value = AxisValues;

            fn expecting(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
                formatter.write_str("an ordered mapping of axes to value lists")
            }

            fn visit_map<M: MapAccess<'de>>(self, mut map: M) -> Result<Self::Value, M::Error> {
                let mut axes = IndexMap::new();
                while let Some(axis) = map.next_key::<String>()? {
                    if axes.contains_key(&axis) {
                        return Err(de::Error::custom(format!("duplicate matrix axis `{axis}`")));
                    }
                    axes.insert(axis, map.next_value::<Vec<AxisValue>>()?);
                }
                Ok(AxisValues { axes })
            }
        }

        deserializer.deserialize_map(MatrixVisitor)
    }
}
