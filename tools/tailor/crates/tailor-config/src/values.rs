//! Cell-local typed values and includes share one lazy, canonical-node resolver.

use std::{
    collections::{BTreeMap, BTreeSet},
    fs, mem,
    path::{Path, PathBuf},
};

use indexmap::IndexMap;
use serde::Deserialize;
use serde_yaml_ng::Value;

use crate::{ConfigError, include::select_node, schema::AxisValues};

pub(crate) fn present_value<'de, D>(deserializer: D) -> Result<Option<Value>, D::Error>
where
    D: serde::Deserializer<'de>,
{
    Value::deserialize(deserializer).map(Some)
}

const SELECT: &str = "$select";
const INCLUDE: &str = "$include";
const MAX_DEPTH: usize = 64;
const MAX_NODES: usize = 100_000;

/// One selected declaration/field contributing to a rendered cell.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ValueSelection {
    /// Reference spelling at the use site.
    pub reference: String,
    /// Fragment and JSON pointer at which the value is consumed.
    pub use_site: String,
    /// Canonical defining file, independent of import aliases.
    pub file: PathBuf,
    /// Selected raw node, after axis lookup and field projection.
    pub pointer: String,
}

#[derive(Debug, Clone, Default, Deserialize)]
#[serde(deny_unknown_fields)]
struct Library {
    #[serde(default)]
    imports: IndexMap<String, PathBuf>,
    #[serde(default)]
    variants: IndexMap<String, Value>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct Selection {
    file: PathBuf,
    pointer: String,
    module: PathBuf,
}

pub(crate) struct Resolver<'a> {
    root: &'a Path,
    main: PathBuf,
    axes: &'a BTreeMap<String, String>,
    matrix: Option<&'a AxisValues>,
    cell: &'a str,
    documents: BTreeMap<PathBuf, Value>,
    libraries: BTreeMap<PathBuf, Library>,
    active: Vec<Selection>,
    pending: Option<String>,
    trace: Vec<ValueSelection>,
    nodes: usize,
}

impl<'a> Resolver<'a> {
    pub(crate) fn new(
        root: &'a Path,
        axes: &'a BTreeMap<String, String>,
        matrix: Option<&'a AxisValues>,
        cell: &'a str,
        imports: &IndexMap<String, PathBuf>,
        variants: &IndexMap<String, Value>,
    ) -> Result<Self, ConfigError> {
        let main = root.join("image.yaml");
        let main = fs::canonicalize(&main).unwrap_or(main);
        let library = Library {
            imports: imports.clone(),
            variants: variants.clone(),
        };
        let mut resolver = Self {
            root,
            main: main.clone(),
            axes,
            matrix,
            cell,
            documents: BTreeMap::new(),
            libraries: BTreeMap::new(),
            active: Vec::new(),
            pending: None,
            trace: Vec::new(),
            nodes: 0,
        };
        resolver.validate_names(&library, &main, "$")?;
        resolver.libraries.insert(main, library);
        Ok(resolver)
    }

    pub(crate) fn resolve(&mut self, value: &mut Value, use_site: &str) -> Result<(), ConfigError> {
        *value = self.walk(mem::take(value), &self.main.clone(), use_site, 0)?;
        Ok(())
    }

    pub(crate) fn take_trace(&mut self) -> Vec<ValueSelection> {
        mem::take(&mut self.trace)
    }

    fn error(&self, file: &Path, at: &str, detail: impl Into<String>) -> ConfigError {
        ConfigError::ValueReference {
            cell: self.cell.to_owned(),
            at: at.to_owned(),
            file: file.to_path_buf(),
            detail: detail.into(),
            chain: self
                .active
                .iter()
                .map(|s| format!("{}#{}", s.file.display(), s.pointer))
                .chain(self.pending.iter().cloned())
                .collect::<Vec<_>>()
                .join(" -> "),
        }
    }

    fn validate_names(&self, library: &Library, file: &Path, at: &str) -> Result<(), ConfigError> {
        for name in library.imports.keys().chain(library.variants.keys()) {
            let mut chars = name.chars();
            if !chars
                .next()
                .is_some_and(|c| c.is_ascii_alphabetic() || c == '_')
                || !chars.all(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '-'))
            {
                return Err(self.error(
                    file,
                    at,
                    format!("invalid name `{name}`; use an ASCII identifier with optional hyphens"),
                ));
            }
        }
        Ok(())
    }

    fn document(&mut self, file: &Path, at: &str) -> Result<Value, ConfigError> {
        if let Some(value) = self.documents.get(file) {
            return Ok(value.clone());
        }
        let text = fs::read_to_string(file)
            .map_err(|e| self.error(file, at, format!("cannot read reference: {e}")))?;
        let value: Value = serde_yaml_ng::from_str(&text)
            .map_err(|e| self.error(file, at, format!("cannot parse reference: {e}")))?;
        self.documents.insert(file.to_path_buf(), value.clone());
        Ok(value)
    }

    fn library(&mut self, file: &Path, at: &str) -> Result<Library, ConfigError> {
        if let Some(library) = self.libraries.get(file) {
            return Ok(library.clone());
        }
        let value = self.document(file, at)?;
        let library: Library = serde_yaml_ng::from_value(value)
            .map_err(|e| self.error(file, at, format!("invalid values library: {e}")))?;
        self.validate_names(&library, file, at)?;
        self.libraries.insert(file.to_path_buf(), library.clone());
        Ok(library)
    }

    fn canonical(&self, file: &Path, at: &str) -> Result<PathBuf, ConfigError> {
        fs::canonicalize(file)
            .map_err(|e| self.error(file, at, format!("cannot locate reference: {e}")))
    }

    fn selected(
        &mut self,
        selection: Selection,
        value: Value,
        module: &Path,
        at: &str,
        depth: usize,
    ) -> Result<Value, ConfigError> {
        if self.active.contains(&selection) {
            let chain = self
                .active
                .iter()
                .chain(std::iter::once(&selection))
                .map(|s| format!("{}#{}", s.file.display(), s.pointer))
                .collect::<Vec<_>>()
                .join(" -> ");
            return Err(ConfigError::IncludeCycle {
                chain: format!("cell {} at {at}: {chain}", self.cell),
            });
        }
        self.active.push(selection);
        let result = self.walk(value, module, at, depth + 1);
        self.active.pop();
        result
    }

    fn select(
        &mut self,
        reference: &str,
        module: &Path,
        at: &str,
        depth: usize,
    ) -> Result<Value, ConfigError> {
        let (qualified, projection) = reference.split_once('#').unwrap_or((reference, ""));
        if !projection.is_empty() && !projection.starts_with('/') {
            return Err(self.error(module, at, "a projection must be a JSON pointer"));
        }
        let (file, name) = if let Some((alias, name)) = qualified.split_once("::") {
            let library = self.library(module, at)?;
            let path = library
                .imports
                .get(alias)
                .ok_or_else(|| self.error(module, at, format!("unknown import `{alias}`")))?;
            let path = module.parent().unwrap_or(self.root).join(path);
            (self.canonical(&path, at)?, name)
        } else {
            (module.to_path_buf(), qualified)
        };
        let library = self.library(&file, at)?;
        let declaration = library.variants.get(name).ok_or_else(|| {
            self.error(
                &file,
                at,
                format!("unknown value `{name}` at /variants/{name}"),
            )
        })?;
        let map = declaration.as_mapping().ok_or_else(|| {
            self.error(
                &file,
                at,
                format!("value `{name}` must be a declaration mapping"),
            )
        })?;
        let mut pointer = format!("/variants/{}", escape(name));
        let mut value = if map.len() == 1 && map.contains_key("value") {
            pointer.push_str("/value");
            map["value"].clone()
        } else if map.len() == 2 && map.contains_key("axes") && map.contains_key("values") {
            let axes: Vec<String> = serde_yaml_ng::from_value(map["axes"].clone())
                .map_err(|e| self.error(&file, at, format!("invalid axes for `{name}`: {e}")))?;
            let mut seen = BTreeSet::new();
            if axes.is_empty() || axes.iter().any(|axis| !seen.insert(axis)) {
                return Err(self.error(
                    &file,
                    at,
                    format!("value `{name}` requires distinct nonempty axes"),
                ));
            }
            pointer.push_str("/values");
            let mut selected = map["values"].clone();
            for axis in axes {
                let coordinate = self
                    .axes
                    .get(&axis)
                    .ok_or_else(|| self.error(&file, at, format!("unknown cell axis `{axis}`")))?;
                let table = selected.as_mapping().ok_or_else(|| {
                    self.error(
                        &file,
                        at,
                        format!("expected table for `{axis}` in `{name}` at {pointer}"),
                    )
                })?;
                let allowed = self.matrix.and_then(|m| m.get(&axis)).ok_or_else(|| {
                    self.error(&file, at, format!("undeclared matrix axis `{axis}`"))
                })?;
                if table.keys().any(|key| {
                    !key.as_str()
                        .is_some_and(|key| allowed.iter().any(|v| v == key))
                }) {
                    return Err(self.error(
                        &file,
                        at,
                        format!("unknown coordinate in `{name}` for axis `{axis}` at {pointer}"),
                    ));
                }
                selected = table.get(coordinate.as_str()).cloned().ok_or_else(|| {
                    self.error(
                        &file,
                        at,
                        format!("missing {axis}={coordinate} in `{name}` at {pointer}"),
                    )
                })?;
                pointer.push('/');
                pointer.push_str(&escape(coordinate));
            }
            selected
        } else {
            return Err(self.error(
                &file,
                at,
                format!("value `{name}` requires value OR axes + values"),
            ));
        };
        value = select_node(value, projection, reference)
            .map_err(|e| self.error(&file, at, e.to_string()))?;
        pointer.push_str(projection);
        self.trace.push(ValueSelection {
            reference: reference.to_owned(),
            use_site: at.to_owned(),
            file: file.clone(),
            pointer: pointer.clone(),
        });
        self.selected(
            Selection {
                file: file.clone(),
                pointer,
                module: file.clone(),
            },
            value,
            &file,
            at,
            depth,
        )
    }

    fn include(
        &mut self,
        reference: &str,
        module: &Path,
        at: &str,
        depth: usize,
    ) -> Result<Value, ConfigError> {
        let (filename, pointer) = match reference.find("#/") {
            Some(index) => (&reference[..index], &reference[index + 1..]),
            None if reference.ends_with('#') => (&reference[..reference.len() - 1], ""),
            None => (reference, ""),
        };
        if filename.is_empty() {
            return Err(ConfigError::IncludePathInvalid {
                path: at.to_owned(),
            });
        }
        let file = self.canonical(&self.root.join(filename), at)?;
        let value = self.document(&file, at)?;
        let value = select_node(value, pointer, reference)
            .map_err(|e| self.error(&file, at, e.to_string()))?;
        self.selected(
            Selection {
                file,
                pointer: pointer.to_owned(),
                module: module.to_path_buf(),
            },
            value,
            module,
            at,
            depth,
        )
    }

    fn walk(
        &mut self,
        value: Value,
        module: &Path,
        at: &str,
        depth: usize,
    ) -> Result<Value, ConfigError> {
        self.nodes += 1;
        if depth > MAX_DEPTH || self.nodes > MAX_NODES {
            return Err(self.error(module, at, "reference expansion budget exceeded"));
        }
        match value {
            Value::Mapping(map) => {
                for directive in [SELECT, INCLUDE] {
                    if let Some(target) = map.get(directive) {
                        if map.len() != 1 {
                            return Err(ConfigError::DirectiveNotSole {
                                directive: directive.to_owned(),
                                path: at.to_owned(),
                            });
                        }
                        let target = target.as_str().ok_or_else(|| {
                            if directive == INCLUDE {
                                ConfigError::IncludePathInvalid {
                                    path: at.to_owned(),
                                }
                            } else {
                                self.error(module, at, "$select requires a string reference")
                            }
                        })?;
                        let previous = self
                            .pending
                            .replace(format!("{} {directive} {target}", module.display()));
                        let result = if directive == SELECT {
                            self.select(target, module, at, depth)
                        } else {
                            self.include(target, module, at, depth)
                        };
                        self.pending = previous;
                        return result;
                    }
                }
                let mut out = serde_yaml_ng::Mapping::new();
                for (key, value) in map {
                    let site = format!("{at}/{}", escape(key.as_str().unwrap_or_default()));
                    out.insert(key, self.walk(value, module, &site, depth + 1)?);
                }
                Ok(Value::Mapping(out))
            }
            Value::Sequence(items) => {
                let mut out = Vec::new();
                for (index, item) in items.into_iter().enumerate() {
                    let splice = item
                        .as_mapping()
                        .is_some_and(|m| m.contains_key(SELECT) || m.contains_key(INCLUDE));
                    let value = self.walk(item, module, &format!("{at}/{index}"), depth + 1)?;
                    if let (true, Value::Sequence(values)) = (splice, &value) {
                        out.extend(values.iter().cloned());
                    } else {
                        out.push(value);
                    }
                }
                Ok(Value::Sequence(out))
            }
            other => Ok(other),
        }
    }
}

fn escape(value: &str) -> String {
    value.replace('~', "~0").replace('/', "~1")
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{load_image, merge_plan, render_image};
    use indoc::indoc;
    use tempfile::TempDir;

    fn write(root: &Path, file: &str, body: &str) {
        let file = root.join(file);
        fs::create_dir_all(file.parent().unwrap()).unwrap();
        fs::write(file, body).unwrap();
    }

    fn render(root: &Path, body: &str) -> Result<Vec<crate::RenderedCell>, ConfigError> {
        write(root, "image.yaml", body);
        render_image(&load_image(root.join("image.yaml"))?, root)
    }

    #[test]
    fn typed_values_preserve_null_lists_records_and_splice_only_reference_items() {
        let root = TempDir::new().unwrap();
        let cells = render(
            root.path(),
            indoc! {"
            name: typed
            base: {path: base.vhdx}
            variants:
              items: {value: [dnf, dnf]}
              empty: {value: []}
              nullable: {value: null}
              record: {value: {enabled: true, count: 7}}
            config:
              items: [first, {$select: items}, {$select: empty}, [nested]]
              nullable: {$select: nullable}
              record: {$select: record}
        "},
        )
        .unwrap();
        let config = &cells[0].ic_config;
        assert_eq!(
            config["items"],
            serde_yaml_ng::from_str::<Value>("[first, dnf, dnf, [nested]]").unwrap()
        );
        assert_eq!(config["nullable"], Value::Null);
        assert_eq!(config["record"]["enabled"], Value::Bool(true));
        assert_eq!(config["record"]["count"].as_i64(), Some(7));
    }

    #[test]
    fn include_expansion_identity_uses_lexical_module() {
        let root = TempDir::new().unwrap();
        write(
            root.path(),
            "a.yaml",
            indoc! {"
            imports: {b: b.yaml}
            variants:
              entry: {value: {$include: shared.yaml}}
              next: {value: {$select: b::entry}}
        "},
        );
        write(
            root.path(),
            "b.yaml",
            indoc! {"
            variants:
              entry: {value: {$include: ./shared.yaml}}
              next: {value: done}
        "},
        );
        write(root.path(), "shared.yaml", "$select: next\n");
        let cells = render(
            root.path(),
            indoc! {"
            name: lexical
            imports: {a: a.yaml}
            base: {path: base.vhdx}
            config: {answer: {$select: a::entry}}
        "},
        )
        .unwrap();
        assert_eq!(cells[0].ic_config["answer"].as_str(), Some("done"));
    }

    #[test]
    fn imports_are_lexical_and_declaring_file_relative_but_includes_stay_image_relative() {
        let root = TempDir::new().unwrap();
        write(
            root.path(),
            "shared/outer.yaml",
            indoc! {"
            imports: {inner: nested/inner.yaml}
            variants:
              packages: {value: [from-library]}
              tools: {value: [{$select: packages}, {$select: inner::extra}, {$include: include.yaml}]}
        "},
        );
        write(
            root.path(),
            "shared/nested/inner.yaml",
            "variants:\n  extra: {value: imported}\n",
        );
        write(root.path(), "include.yaml", "[image-relative]\n");
        let cells = render(
            root.path(),
            indoc! {"
            name: lexical
            imports: {platform: shared/outer.yaml, unused: missing.yaml}
            base: {path: base.vhdx}
            variants:
              packages: {value: [caller-must-not-shadow]}
            config:
              packages: {$select: platform::tools}
        "},
        )
        .unwrap();
        assert_eq!(
            cells[0].ic_config["packages"],
            serde_yaml_ng::from_str::<Value>("[from-library, imported, image-relative]").unwrap()
        );
    }

    #[test]
    fn selected_record_projection_and_unselected_axis_rows_stay_lazy() {
        let root = TempDir::new().unwrap();
        let cells = render(
            root.path(),
            indoc! {"
            name: lazy
            matrix: {distro: [azl3, azl4]}
            selectors: {exclude: [{distro: azl4}]}
            base: {path: base.vhdx}
            variants:
              record:
                axes: [distro]
                values:
                  azl3:
                    good: {answer: 42}
                    unused: {$select: absent}
                  azl4: {$include: missing.yaml}
              unused: {value: {$select: unused}}
            config: {$select: record#/good}
        "},
        )
        .unwrap();
        assert_eq!(cells.len(), 1);
        assert_eq!(cells[0].ic_config["answer"].as_i64(), Some(42));
    }

    #[test]
    fn metadata_fields_are_selected_before_decoding_and_preserve_matrix_order() {
        let root = TempDir::new().unwrap();
        let cells = render(
            root.path(),
            indoc! {"
            name: vm
            matrix: {scenario: [base, update], distro: [azl3, azl4]}
            variants:
              source:
                axes: [distro]
                values:
                  azl3: {path: three.vhdx}
                  azl4: {path: four.vhdx}
              layout:
                axes: [scenario]
                values:
                  base: {outputs: [{format: qcow2}]}
                  update: {outputs: [{format: cosi}]}
              rpms: {value: [../../bin/RPMS, extra.repo]}
            base: {$select: source}
            outputs: {$select: layout#/outputs}
            rpmSources: {$select: rpms}
            config: {}
        "},
        )
        .unwrap();
        assert_eq!(cells.len(), 4);
        assert_eq!(
            cells[0].tuple.values,
            vec![
                ("scenario".to_owned(), "base".to_owned()),
                ("distro".to_owned(), "azl3".to_owned()),
            ]
        );
        assert_eq!(cells[0].outputs[0].format, crate::OutputFormat::Qcow2);
        assert_eq!(cells[2].outputs[0].format, crate::OutputFormat::Cosi);
        assert!(
            matches!(&cells[1].base, crate::BaseSource::Path { path, .. } if path == Path::new("four.vhdx"))
        );
        assert_eq!(
            cells[3].rpm_sources,
            vec![PathBuf::from("../../bin/RPMS"), PathBuf::from("extra.repo")]
        );
    }

    #[test]
    fn includes_and_selections_detect_the_same_canonical_node_cycle() {
        let root = TempDir::new().unwrap();
        let error = render(
            root.path(),
            indoc! {"
            name: cycle
            base: {path: base.vhdx}
            variants:
              loop:
                value: {$include: ./image.yaml#/variants/loop/value}
            config: {$select: loop}
        "},
        )
        .unwrap_err();
        assert!(matches!(error, ConfigError::IncludeCycle { .. }));
        let message = error.to_string();
        assert!(message.contains("cycle"));
        assert!(message.contains("image.yaml#/variants/loop/value"));
        assert!(message.contains("config"));
    }

    #[test]
    fn include_projection_errors_retain_consuming_cell_and_reference_chain() {
        let root = TempDir::new().unwrap();
        write(root.path(), "payload.yaml", "present: value\n");
        for reference in ["payload.yaml#/missing", "payload.yaml#/present~2"] {
            write(
                root.path(),
                "library.yaml",
                &format!("variants:\n  entry:\n    value: {{$include: '{reference}'}}\n"),
            );
            let error = render(
                root.path(),
                indoc! {"
                name: contextual
                matrix: {distro: [azl4]}
                imports: {platform: library.yaml}
                base: {path: base.vhdx}
                config: {answer: {$select: platform::entry}}
            "},
            )
            .unwrap_err();
            assert!(matches!(error, ConfigError::ValueReference { .. }));
            let message = error.to_string();
            for expected in [
                "contextual_azl4",
                "config/answer",
                "library.yaml#/variants/entry/value",
                reference,
                "reference chain",
            ] {
                assert!(message.contains(expected), "{expected}: {message}");
            }
        }
    }

    #[test]
    fn missing_coordinates_report_cell_file_use_site_and_reference_chain() {
        let root = TempDir::new().unwrap();
        write(
            root.path(),
            "platform.yaml",
            "variants:\n  packages:\n    axes: [distro]\n    values: {azl3: [dnf]}\n",
        );
        let error = render(
            root.path(),
            indoc! {"
            name: missing
            matrix: {distro: [azl4, azl3]}
            imports: {platform: platform.yaml}
            base: {path: base.vhdx}
            config: {packages: {$select: platform::packages}}
        "},
        )
        .unwrap_err()
        .to_string();
        for expected in [
            "azl4",
            "platform.yaml",
            "config/packages",
            "missing distro=azl4",
            "reference chain",
        ] {
            assert!(error.contains(expected), "{expected}: {error}");
        }
    }

    #[test]
    fn projections_use_json_pointer_escaping_and_reject_noncanonical_sequence_indices() {
        let root = TempDir::new().unwrap();
        let body = indoc! {"
            name: projection
            base: {path: base.vhdx}
            variants:
              record: {value: {'a/b': {'~key': [first, second]}}}
            config: {chosen: {$select: 'record#/a~1b/~0key/1'}}
        "};
        let cells = render(root.path(), body).unwrap();
        assert_eq!(cells[0].ic_config["chosen"].as_str(), Some("second"));
        for pointer in ["/a~2b", "/a~1b/~0key/01", "/a~1b/missing"] {
            let invalid = body.replace("/a~1b/~0key/1", pointer);
            assert!(render(root.path(), &invalid).is_err());
        }
    }

    #[test]
    fn typed_values_in_external_fragments_preserve_explicit_merge_and_base_exclusivity() {
        let root = TempDir::new().unwrap();
        write(
            root.path(),
            "by-distro/azl4.yaml",
            indoc! {"
            config:
              items: {$append: [{$select: extra}]}
              scalar: {$set: {$select: replacement}}
            outputs: {$set: {$select: formats}}
        "},
        );
        let body = indoc! {"
            name: external
            matrix: {distro: [azl3, azl4]}
            base: {path: base.vhdx}
            variants:
              extra: {value: [next, next]}
              replacement: {value: new}
              formats: {value: [{format: cosi}]}
            config: {items: [first], scalar: old}
        "};
        let cells = render(root.path(), body).unwrap();
        assert_eq!(
            cells[1].ic_config["items"],
            serde_yaml_ng::from_str::<Value>("[first, next, next]").unwrap()
        );
        assert_eq!(cells[1].ic_config["scalar"].as_str(), Some("new"));
        write(
            root.path(),
            "by-distro/azl4.yaml",
            "base: {oci: {uri: registry/base:4}}\n",
        );
        assert!(matches!(
            render(root.path(), body),
            Err(ConfigError::AmbiguousBase { .. })
        ));
    }

    #[test]
    fn explain_reports_the_selected_record_field_not_unreachable_fields() {
        let root = TempDir::new().unwrap();
        render(
            root.path(),
            indoc! {"
            name: explanation
            variants:
              layout: {value: {size: 4G, unused: {$select: absent}}}
            base: {path: base.vhdx}
            config: {size: {$select: layout#/size}}
        "},
        )
        .unwrap();
        let image = load_image(root.path().join("image.yaml")).unwrap();
        let steps = merge_plan(&image, root.path(), &BTreeMap::new()).unwrap();
        let selected = &steps[0].selections;
        assert_eq!(selected.len(), 1);
        assert_eq!(selected[0].pointer, "/variants/layout/value/size");
        assert!(selected[0].use_site.ends_with("#/config/size"));
    }

    #[test]
    fn malformed_names_reference_shapes_and_static_positions_are_rejected() {
        let root = TempDir::new().unwrap();
        for body in [
            "name: bad\nbase: {path: x}\nvariants: {'a::b': {value: 1}}\nconfig: {}\n",
            "name: bad\nbase: {path: x}\nconfig: {x: {$select: 7}}\n",
            "name: bad\nbase: {path: x}\nconfig: {x: {$select: choice, other: 1}}\n",
            "name: {$select: choice}\nbase: {path: x}\nconfig: {}\n",
        ] {
            assert!(render(root.path(), body).is_err(), "{body}");
        }
    }

    #[test]
    fn null_rpm_sources_are_not_silently_treated_as_an_omitted_list() {
        let root = TempDir::new().unwrap();
        let prefix = "name: nullable\nbase: {path: base.vhdx}\nconfig: {}\n";
        assert!(render(root.path(), prefix).is_ok());
        assert!(render(root.path(), &format!("{prefix}rpmSources: []\n")).is_ok());
        assert!(render(root.path(), &format!("{prefix}rpmSources: null\n")).is_err());
    }

    #[test]
    fn an_acyclic_reference_chain_has_a_controlled_expansion_limit() {
        let root = TempDir::new().unwrap();
        let declarations = (0..70)
            .map(|index| format!("  v{index}: {{value: {{$select: v{}}}}}", index + 1))
            .collect::<Vec<_>>()
            .join("\n");
        let body = format!(
            "name: deep\nbase: {{path: base.vhdx}}\nvariants:\n{declarations}\nconfig: {{$select: v0}}\n"
        );
        let error = render(root.path(), &body).unwrap_err().to_string();
        assert!(error.contains("budget"), "{error}");
        assert!(error.contains("deep"), "{error}");
    }
}
