use std::collections::{BTreeMap, BTreeSet};

use serde::{Deserialize, Deserializer};
use serde_yaml_ng::{Number, Value};

use crate::ConfigError;

use super::{Form, SCHEMA_VERSION, WorkOrder, WorkOrderSelection};

const ROOT_FIELD: &str = "$";

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct WorkOrderInput {
    schema_version: Number,
    #[serde(default, deserialize_with = "deserialize_present")]
    description: Option<String>,
    #[serde(default, deserialize_with = "deserialize_present")]
    images: Option<Vec<String>>,
    #[serde(default, deserialize_with = "deserialize_present")]
    select: Option<BTreeMap<String, Vec<String>>>,
    #[serde(default, deserialize_with = "deserialize_present")]
    selections: Option<Vec<SelectionInput>>,
    #[serde(default, deserialize_with = "deserialize_present")]
    slugs: Option<Vec<String>>,
    #[serde(default, deserialize_with = "deserialize_present")]
    cells: Option<Vec<String>>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SelectionInput {
    images: Vec<String>,
    #[serde(default, deserialize_with = "deserialize_present")]
    select: Option<BTreeMap<String, Vec<String>>>,
}

pub(super) fn parse(input: &str) -> Result<WorkOrder, ConfigError> {
    // Value preserves scalar types and rejects duplicate mapping keys before typed deserialization.
    let value: Value = serde_yaml_ng::from_str(input).map_err(|error| {
        let detail = error.location().map_or_else(
            || "invalid YAML/JSON".to_owned(),
            |at| {
                format!(
                    "invalid YAML/JSON at line {}, column {}",
                    at.line(),
                    at.column()
                )
            },
        );
        invalid(ROOT_FIELD, detail)
    })?;
    let input: WorkOrderInput = serde_path_to_error::deserialize(value).map_err(|error| {
        // Serde's error text can quote payload values; retain only the structural path.
        let path = if error.path().iter().next().is_none() {
            ROOT_FIELD.to_owned()
        } else {
            error.path().to_string()
        };
        invalid(path, "invalid field structure or type")
    })?;
    input.try_into()
}

impl TryFrom<WorkOrderInput> for WorkOrder {
    type Error = ConfigError;

    fn try_from(input: WorkOrderInput) -> Result<Self, Self::Error> {
        if input.schema_version.as_f64() != Some(f64::from(SCHEMA_VERSION)) {
            return Err(invalid("schemaVersion", "must be integer 1"));
        }
        let form = match (
            input.images,
            input.selections,
            input.slugs,
            input.cells,
            input.select,
        ) {
            (Some(images), None, slugs, None, select) => Form::Images(
                SelectionInput { images, select }.validate(ROOT_FIELD)?,
                optional_names(slugs, "slugs")?,
            ),
            (None, Some(clauses), slugs, None, None) => {
                if clauses.is_empty() {
                    return Err(invalid("selections", "must be a nonempty list"));
                }
                let clauses = clauses
                    .into_iter()
                    .enumerate()
                    .map(|(index, clause)| clause.validate(&format!("selections[{index}]")))
                    .collect::<Result<Vec<_>, _>>()?;
                Form::Selections(clauses, optional_names(slugs, "slugs")?)
            }
            (None, None, Some(slugs), None, None) => Form::Slugs(names(slugs, "slugs")?),
            (None, None, None, Some(cells), None) => Form::Cells(names(cells, "cells")?),
            _ => {
                return Err(invalid(
                    ROOT_FIELD,
                    "expected exactly one of images, selections, slugs-only or cells-only; select requires images",
                ));
            }
        };
        Ok(Self {
            description: input.description,
            form,
        })
    }
}

impl SelectionInput {
    fn validate(self, at: &str) -> Result<WorkOrderSelection, ConfigError> {
        let images = names(self.images, &format!("{at}.images"))?;
        if let Some(select) = &self.select {
            let select_at = format!("{at}.select");
            if select.is_empty() {
                return Err(invalid(select_at, "must be nonempty"));
            }
            for (axis, values) in select {
                if axis.trim().is_empty() {
                    return Err(invalid(&select_at, "axis names must be nonblank strings"));
                }
                validate_names(values, &format!("{select_at}.{axis}"))?;
            }
        }
        Ok(WorkOrderSelection {
            images,
            select: self.select.unwrap_or_default(),
        })
    }
}

fn names(values: Vec<String>, at: &str) -> Result<Vec<String>, ConfigError> {
    validate_names(&values, at)?;
    Ok(values)
}

fn validate_names(values: &[String], at: &str) -> Result<(), ConfigError> {
    if values.is_empty() {
        return Err(invalid(at, "must be a nonempty list"));
    }
    let mut seen = BTreeSet::new();
    for (index, name) in values.iter().enumerate() {
        if name.trim().is_empty() {
            return Err(invalid(
                format!("{at}[{index}]"),
                "must be a nonblank string",
            ));
        }
        if !seen.insert(name) {
            return Err(invalid(format!("{at}[{index}]"), "duplicate value"));
        }
    }
    Ok(())
}

fn optional_names(values: Option<Vec<String>>, at: &str) -> Result<Vec<String>, ConfigError> {
    values
        .map(|values| names(values, at))
        .transpose()
        .map(Option::unwrap_or_default)
}

// Defaults allow omission, but explicit null must still deserialize as T and fail.
fn deserialize_present<'de, D, T>(deserializer: D) -> Result<Option<T>, D::Error>
where
    D: Deserializer<'de>,
    T: Deserialize<'de>,
{
    T::deserialize(deserializer).map(Some)
}

fn invalid(field: impl Into<String>, detail: impl Into<String>) -> ConfigError {
    ConfigError::WorkOrder {
        field: field.into(),
        detail: detail.into(),
    }
}
