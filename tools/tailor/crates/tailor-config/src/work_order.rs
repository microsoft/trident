//! Strict, workspace-independent work-order structure. Names are never normalized.

use std::{collections::BTreeMap, slice};

use serde::{Serialize, Serializer, ser::SerializeMap};

use crate::ConfigError;

mod input;

const SCHEMA_VERSION: u8 = 1;

/// A workspace image slice; each filter applies independently to every named image.
#[derive(Debug, Clone, Serialize)]
pub struct WorkOrderSelection {
    images: Vec<String>,
    #[serde(skip_serializing_if = "BTreeMap::is_empty")]
    select: BTreeMap<String, Vec<String>>,
}

impl WorkOrderSelection {
    pub fn images(&self) -> &[String] {
        &self.images
    }

    pub fn select(&self) -> &BTreeMap<String, Vec<String>> {
        &self.select
    }
}

#[derive(Debug, Clone)]
enum Form {
    Images(WorkOrderSelection, Vec<String>),
    Selections(Vec<WorkOrderSelection>, Vec<String>),
    Slugs(Vec<String>),
    Cells(Vec<String>),
}

/// Requested roots, not a frozen build: every form still expands workspace dependencies.
#[derive(Debug, Clone)]
pub struct WorkOrder {
    description: Option<String>,
    form: Form,
}

impl WorkOrder {
    /// Parse one YAML or JSON object. Parser diagnostics deliberately omit raw payloads.
    pub fn parse(input: &str) -> Result<Self, ConfigError> {
        input::parse(input)
    }

    /// Construct a resolved order from known, validated, nonempty requested roots.
    pub fn resolved(slugs: Vec<String>) -> Self {
        Self {
            description: None,
            form: Form::Cells(slugs),
        }
    }

    pub fn description(&self) -> Option<&str> {
        self.description.as_deref()
    }

    pub fn selections(&self) -> &[WorkOrderSelection] {
        match &self.form {
            Form::Images(selection, _) => slice::from_ref(selection),
            Form::Selections(selections, _) => selections,
            Form::Slugs(_) | Form::Cells(_) => &[],
        }
    }

    /// Exact roots are additive to image slices, never filtered by them.
    pub fn exact_slugs(&self) -> &[String] {
        match &self.form {
            Form::Images(_, slugs)
            | Form::Selections(_, slugs)
            | Form::Slugs(slugs)
            | Form::Cells(slugs) => slugs,
        }
    }
}

impl Serialize for WorkOrder {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        let mut map = serializer.serialize_map(None)?;
        map.serialize_entry("schemaVersion", &SCHEMA_VERSION)?;
        if let Some(description) = &self.description {
            map.serialize_entry("description", description)?;
        }
        match &self.form {
            Form::Images(selection, slugs) => {
                map.serialize_entry("images", &selection.images)?;
                if !selection.select.is_empty() {
                    map.serialize_entry("select", &selection.select)?;
                }
                if !slugs.is_empty() {
                    map.serialize_entry("slugs", slugs)?;
                }
            }
            Form::Selections(selections, slugs) => {
                map.serialize_entry("selections", selections)?;
                if !slugs.is_empty() {
                    map.serialize_entry("slugs", slugs)?;
                }
            }
            Form::Slugs(slugs) => map.serialize_entry("slugs", slugs)?,
            Form::Cells(slugs) => map.serialize_entry("cells", slugs)?,
        }
        map.end()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn four_forms_and_serialization_round_trip() {
        for input in [
            "schemaVersion: 1\nimages: [gizmo]\nselect: {arch: [amd64]}\nslugs: [other]",
            "schemaVersion: 1\nselections: [{images: [gizmo]}, {images: [qemu]}]\nslugs: [other]",
            r#"{"schemaVersion":1,"slugs":["exact"],"description":""}"#,
            "schemaVersion: 1\ncells: [exact]",
        ] {
            let order = WorkOrder::parse(input).unwrap();
            let serialized = serde_yaml_ng::to_string(&order).unwrap();
            let reparsed = WorkOrder::parse(&serialized).unwrap();
            assert_eq!(serde_yaml_ng::to_string(&reparsed).unwrap(), serialized);
        }
    }

    #[test]
    fn work_order_accepts_integral_numeric_versions_in_every_form() {
        for selection in [
            r#""images":["app"]"#,
            r#""selections":[{"images":["app"]}]"#,
            r#""slugs":["app_amd64_cosi"]"#,
            r#""cells":["app_amd64_cosi"]"#,
        ] {
            for version in ["1", "1.0", "1e0"] {
                WorkOrder::parse(&format!(r#"{{"schemaVersion":{version},{selection}}}"#)).unwrap();
            }
            for version in ["0", "2", "1.5", r#""1""#, "true", "null"] {
                WorkOrder::parse(&format!(r#"{{"schemaVersion":{version},{selection}}}"#))
                    .unwrap_err();
            }
        }
    }

    #[test]
    fn rejects_invalid_structure_without_raw_parser_payload() {
        for extra in [
            "",
            "images: []",
            "images: null",
            "slugs: []",
            "cells: null",
            "slugs: [a, a]",
            "slugs: [' ']",
            "slugs: [1]",
            "slugs: [true]",
            "images: {a: b}",
            "description: 1\nslugs: [a]",
            "images: [a]\nselect: {1: [x]}",
            "1: ignored\nslugs: [a]",
            "select: {arch: [amd64]}",
            "images: [a]\nselect: {}",
            "images: [a]\nselect: null",
            "images: [a]\nselect: {arch: []}",
            "images: [a]\nselect: {arch: [x, x]}",
            "images: [a]\nselect: {' ': [x]}",
            "images: [a]\nslugs: null",
            "images: [a]\ndescription: null",
            "images: [a]\nunknown: secret",
            "images: [a]\ncells: [b]",
            "images: [a]\nselections: [{images: [b]}]",
            "selections: []",
            "selections: null",
            "selections: [{images: []}]",
            "selections: [{images: [a], unknown: true}]",
            "selections: [{images: [a], select: null}]",
            "cells: [a]\nslugs: [b]",
            "cells: [a]\nselect: {arch: [amd64]}",
        ] {
            WorkOrder::parse(&format!("schemaVersion: 1\n{extra}")).unwrap_err();
        }
        for version in ["0", "2", "1.5", "'1'", "true", "null"] {
            WorkOrder::parse(&format!("schemaVersion: {version}\nslugs: [a]")).unwrap_err();
        }
        WorkOrder::parse("slugs: [a]").unwrap_err();
        WorkOrder::parse("schemaVersion: 1\nschemaVersion: 1\nslugs: [a]").unwrap_err();
        let error = WorkOrder::parse("secret malformed [")
            .unwrap_err()
            .to_string();
        assert!(!error.contains("secret"));
    }

    #[test]
    fn duplicate_fields_and_selector_keys_are_rejected() {
        for input in [
            "schemaVersion: 1\nimages: [a]\nimages: [b]",
            r#"{"schemaVersion":1,"slugs":["a"],"slugs":["b"]}"#,
            "schemaVersion: 1\nselections: [{images: [a], images: [b]}]",
            "schemaVersion: 1\nimages: [a]\nselect: {arch: [amd64], arch: [arm64]}",
        ] {
            WorkOrder::parse(input).unwrap_err();
        }
    }

    #[test]
    fn structural_errors_keep_field_paths_without_payload_values() {
        for (fields, expected_path) in [
            ("description: [payload-marker]\nslugs: [a]", "description"),
            (
                "selections: [{images: payload-marker}]",
                "selections[0].images",
            ),
            ("images: [a]\nselect: {arch: payload-marker}", "select.arch"),
        ] {
            let error = WorkOrder::parse(&format!("schemaVersion: 1\n{fields}")).unwrap_err();
            assert!(
                matches!(&error, ConfigError::WorkOrder { field, .. } if field == expected_path),
                "got {error:?}"
            );
            assert!(!error.to_string().contains("payload-marker"));
        }
    }
}
