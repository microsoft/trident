use std::{collections::BTreeSet, fmt};

use indexmap::IndexMap;
use serde::Serialize;

use crate::{
    error::ConfigError,
    schema::{Selector, Selectors},
    types::OutputFormat,
};

mod declaration;

use declaration::AxisValue;

const INCLUDE: &str = "include";
const EXCLUDE: &str = "exclude";

/// Ordered matrix declarations. A value may open a conditional child matrix.
#[derive(Debug, Clone, Default, Serialize)]
#[serde(transparent)]
pub struct AxisValues {
    pub(crate) axes: IndexMap<String, Vec<AxisValue>>,
}

impl AxisValues {
    /// Declared axis/value domains, including conditional branches removed by selectors.
    pub fn domain(&self) -> IndexMap<String, Vec<String>> {
        let mut domain = IndexMap::new();
        self.collect_domain(&mut domain);
        domain
    }

    fn collect_domain(&self, domain: &mut IndexMap<String, Vec<String>>) {
        for (axis, values) in &self.axes {
            domain.entry(axis.clone()).or_default();
            for value in values {
                let declared = domain.entry(axis.clone()).or_default();
                if !declared.iter().any(|name| name == value.name()) {
                    declared.push(value.name().to_owned());
                }
                if let Some(children) = value.children() {
                    children.collect_domain(domain);
                }
            }
        }
    }

    fn fmt_scope(&self, formatter: &mut fmt::Formatter<'_>, depth: usize) -> fmt::Result {
        let indent = "  ".repeat(depth);
        let width = self.axes.keys().map(String::len).max().unwrap_or(0);
        for (axis, values) in &self.axes {
            let names: Vec<&str> = values.iter().map(AxisValue::name).collect();
            writeln!(formatter, "{indent}{axis:<width$} : {}", names.join(", "))?;
            for value in values {
                if let Some(children) = value.children() {
                    writeln!(formatter, "{indent}  {axis}={}:", value.name())?;
                    children.fmt_scope(formatter, depth + 2)?;
                }
            }
        }
        Ok(())
    }

    pub(crate) fn validate(&self) -> Result<BTreeSet<String>, ConfigError> {
        self.validate_scope("matrix")
    }

    fn validate_scope(&self, path: &str) -> Result<BTreeSet<String>, ConfigError> {
        let mut scope_names = BTreeSet::new();
        for (axis, values) in &self.axes {
            let axis_path = format!("{path}.{axis}");
            if axis.is_empty() {
                return Err(invalid_matrix(path, "axis names must not be empty"));
            }
            if values.is_empty() {
                return Err(ConfigError::EmptyAxis {
                    axis: if path == "matrix" {
                        axis.clone()
                    } else {
                        axis_path
                    },
                });
            }
            let mut value_names = BTreeSet::new();
            let mut branch_names = BTreeSet::from([axis.clone()]);
            for value in values {
                if value.name().is_empty() {
                    return Err(invalid_matrix(&axis_path, "values must not be empty"));
                }
                if !value_names.insert(value.name()) {
                    return Err(invalid_matrix(
                        &axis_path,
                        format!("duplicate value `{}`", value.name()),
                    ));
                }
                if let Some(children) = value.children() {
                    let value_path = format!("{axis_path}.{}", value.name());
                    if children.axes.is_empty() {
                        return Err(invalid_matrix(&value_path, "a branch needs child axes"));
                    }
                    let child_names = children.validate_scope(&value_path)?;
                    if child_names.contains(axis) {
                        return Err(invalid_matrix(
                            &value_path,
                            format!("axis `{axis}` repeats an ancestor"),
                        ));
                    }
                    branch_names.extend(child_names);
                }
            }
            if let Some(duplicate) = scope_names.intersection(&branch_names).next() {
                return Err(invalid_matrix(
                    &axis_path,
                    format!("axis `{duplicate}` can occur twice in one cell"),
                ));
            }
            scope_names.extend(branch_names);
        }
        Ok(scope_names)
    }
}

impl fmt::Display for AxisValues {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        self.fmt_scope(formatter, 1)
    }
}

fn invalid_matrix(path: &str, reason: impl Into<String>) -> ConfigError {
    ConfigError::InvalidMatrix {
        path: path.to_owned(),
        reason: reason.into(),
    }
}

/// One expanded matrix cell: ordered `(axis, value)` pairs in matrix-declared order.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AxisTuple {
    pub values: Vec<(String, String)>,
}

impl AxisTuple {
    /// The axis-coordinate portion of a cell slug: values joined by `_`, in matrix order.
    pub fn coordinate(&self) -> String {
        self.values
            .iter()
            .map(|(_, value)| value.as_str())
            .collect::<Vec<_>>()
            .join("_")
    }

    /// The value pinned to `axis`, if this tuple includes it.
    pub fn get(&self, axis: &str) -> Option<&str> {
        self.values
            .iter()
            .find(|(name, _)| name == axis)
            .map(|(_, value)| value.as_str())
    }
}

/// The full output basename for a cell: `<image>_<axis values, in order>_<format>`
/// (`meta/docs/2026-06-22-design.md` §10).
pub fn cell_slug(image_name: &str, tuple: &AxisTuple, format: OutputFormat) -> String {
    let coordinate = tuple.coordinate();
    format!("{image_name}_{coordinate}_{format}")
}

/// Expand the `matrix:` axes into cells, then apply the `selectors:` block:
///
/// - each value's child matrix expands recursively before crossing with the next axis;
/// - if `include` is non-empty, keep only cells matched by some `include` selector (allowlist);
/// - then drop every cell matched by some `exclude` selector (denylist — always wins).
///
/// Validates that axes are non-empty and that every selector references declared axes/values, and
/// errors if the result is empty (the product had cells but the selectors removed them all).
pub fn expand(
    axes: &AxisValues,
    selectors: Option<&Selectors>,
) -> Result<Vec<AxisTuple>, ConfigError> {
    axes.validate()?;
    if let Some(selectors) = selectors {
        validate_selectors(axes, selectors)?;
    }

    let product = cartesian(axes);
    let had_cells = !product.is_empty();

    let mut cells: Vec<AxisTuple> = match selectors {
        Some(s) if !s.include.is_empty() => product
            .into_iter()
            .filter(|cell| s.include.iter().any(|sel| section_matches(sel, cell)))
            .collect(),
        _ => product,
    };
    if let Some(s) = selectors {
        cells.retain(|cell| !s.exclude.iter().any(|sel| section_matches(sel, cell)));
    }

    if had_cells && cells.is_empty() {
        return Err(ConfigError::EmptySelection);
    }
    Ok(cells)
}

fn cartesian(axes: &AxisValues) -> Vec<AxisTuple> {
    let mut product: Vec<Vec<(String, String)>> = vec![Vec::new()];
    for (axis, values) in &axes.axes {
        let mut branches = Vec::new();
        for value in values {
            let children = value
                .children()
                .map_or_else(|| vec![AxisTuple { values: Vec::new() }], cartesian);
            for child in children {
                let mut row = vec![(axis.clone(), value.name().to_owned())];
                row.extend(child.values);
                branches.push(row);
            }
        }
        let mut next = Vec::new();
        for partial in &product {
            for branch in &branches {
                let mut row = partial.clone();
                row.extend(branch.iter().cloned());
                next.push(row);
            }
        }
        product = next;
    }
    product
        .into_iter()
        .map(|values| AxisTuple { values })
        .collect()
}

/// A selector (sub-cube) matches a cell when every axis it pins contains the cell's value for that
/// axis; axes the selector omits match unconditionally.
fn section_matches(selector: &Selector, cell: &AxisTuple) -> bool {
    selector
        .iter()
        .all(|(axis, allowed)| cell.get(axis).is_some_and(|value| allowed.contains(value)))
}

fn validate_selectors(axes: &AxisValues, selectors: &Selectors) -> Result<(), ConfigError> {
    let domain = axes.domain();
    let check = |selector: &Selector, label: &'static str| -> Result<(), ConfigError> {
        for (axis, allowed) in selector {
            let declared = domain
                .get(axis)
                .ok_or_else(|| ConfigError::SelectorUnknownAxis {
                    selector: label,
                    axis: axis.clone(),
                })?;
            for value in allowed {
                if !declared.contains(value) {
                    return Err(ConfigError::SelectorUnknownValue {
                        selector: label,
                        axis: axis.clone(),
                        value: value.clone(),
                    });
                }
            }
        }
        Ok(())
    };
    for selector in &selectors.include {
        check(selector, INCLUDE)?;
    }
    for selector in &selectors.exclude {
        check(selector, EXCLUDE)?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    use indoc::indoc;

    fn axes(yaml: &str) -> AxisValues {
        serde_yaml_ng::from_str(yaml).unwrap()
    }

    fn selectors(yaml: &str) -> Selectors {
        serde_yaml_ng::from_str(yaml).unwrap()
    }

    fn coords(cells: &[AxisTuple]) -> Vec<String> {
        cells.iter().map(AxisTuple::coordinate).collect()
    }

    #[test]
    fn cartesian_product_preserves_declared_order() {
        let a = axes(indoc! {"
            variant: [grub, root-verity]
            arch: [amd64, arm64]
        "});
        assert_eq!(
            coords(&expand(&a, None).unwrap()),
            [
                "grub_amd64",
                "grub_arm64",
                "root-verity_amd64",
                "root-verity_arm64"
            ]
        );
    }

    #[test]
    fn slug_is_image_axes_format() {
        let a = axes(indoc! {"
            variant: [grub]
            arch: [amd64]
            release: ['4.0']
            phase: [base]
        "});
        let cells = expand(&a, None).unwrap();
        assert_eq!(
            cell_slug("trident-vm-testimage", &cells[0], OutputFormat::Cosi),
            "trident-vm-testimage_grub_amd64_4.0_base_cosi"
        );
    }

    #[test]
    fn exclude_drops_matching_cells() {
        let a = axes("variant: [grub, usr-verity]\nrelease: ['3.0', '4.0']");
        let s = selectors(indoc! {"
            exclude:
              - { variant: usr-verity, release: '3.0' }
        "});
        let cells = expand(&a, Some(&s)).unwrap();
        assert_eq!(cells.len(), 3);
        assert!(
            !cells
                .iter()
                .any(|c| c.get("variant") == Some("usr-verity") && c.get("release") == Some("3.0"))
        );
    }

    #[test]
    fn exclude_with_a_list_value_drops_each() {
        let a = axes("arch: [amd64, arm64]\nvariant: [plain, root, usr]");
        let s = selectors(indoc! {"
            exclude:
              - { arch: arm64, variant: [root, usr] }
        "});
        // 2×3=6 minus arm64×{root,usr}=2 → 4
        let cells = expand(&a, Some(&s)).unwrap();
        assert_eq!(cells.len(), 4);
        assert!(
            !cells
                .iter()
                .any(|c| c.get("arch") == Some("arm64") && c.get("variant") != Some("plain"))
        );
    }

    #[test]
    fn include_is_an_allowlist_union_with_omitted_axes_expanding() {
        let a = axes("arch: [amd64, arm64]\nruntime: [host, container]\nvariant: [plain, verity]");
        let s = selectors(indoc! {"
            include:
              - { arch: amd64 }                         # every amd64 cell (4)
              - { arch: arm64, runtime: host, variant: plain }  # plus one arm64 cell
        "});
        let cells = expand(&a, Some(&s)).unwrap();
        assert_eq!(cells.len(), 5);
        // all amd64 present, only the host/plain arm64 present
        assert_eq!(
            cells
                .iter()
                .filter(|c| c.get("arch") == Some("amd64"))
                .count(),
            4
        );
        let arm: Vec<_> = cells
            .iter()
            .filter(|c| c.get("arch") == Some("arm64"))
            .collect();
        assert_eq!(arm.len(), 1);
        assert_eq!(arm[0].get("runtime"), Some("host"));
        assert_eq!(arm[0].get("variant"), Some("plain"));
    }

    #[test]
    fn exclude_wins_over_include() {
        let a = axes("arch: [amd64, arm64]");
        let s = selectors(indoc! {"
            include:
              - { arch: amd64 }
              - { arch: arm64 }
            exclude:
              - { arch: arm64 }
        "});
        let cells = expand(&a, Some(&s)).unwrap();
        assert_eq!(coords(&cells), ["amd64"]);
    }

    #[test]
    fn empty_axis_is_an_error() {
        let err = expand(&axes("variant: []"), None).unwrap_err();
        assert!(matches!(err, ConfigError::EmptyAxis { .. }), "got {err:?}");
    }

    #[test]
    fn selector_with_undeclared_value_is_an_error() {
        let a = axes("variant: [grub]");
        let s = selectors("exclude:\n  - { variant: nope }");
        let err = expand(&a, Some(&s)).unwrap_err();
        assert!(
            matches!(err, ConfigError::SelectorUnknownValue { .. }),
            "got {err:?}"
        );
    }

    #[test]
    fn selector_with_undeclared_axis_is_an_error() {
        let a = axes("variant: [grub]");
        let s = selectors("include:\n  - { nope: x }");
        let err = expand(&a, Some(&s)).unwrap_err();
        assert!(
            matches!(err, ConfigError::SelectorUnknownAxis { .. }),
            "got {err:?}"
        );
    }

    #[test]
    fn selecting_no_cells_is_an_error() {
        let a = axes("arch: [amd64, arm64]");
        let s = selectors("exclude:\n  - { arch: amd64 }\n  - { arch: arm64 }");
        let err = expand(&a, Some(&s)).unwrap_err();
        assert!(matches!(err, ConfigError::EmptySelection), "got {err:?}");
    }

    #[test]
    fn conditional_axes_expand_depth_first_without_phantom_coordinates() {
        let a = axes(indoc! {"
            type:
              - container
              - kata:
                  runtime:
                    - qemu:
                        accel: [kvm, tcg]
                    - openvmm
                  mode: [normal, debug]
            arch: [arm64]
        "});
        let cells = expand(&a, None).unwrap();
        assert_eq!(
            coords(&cells),
            [
                "container_arm64",
                "kata_qemu_kvm_normal_arm64",
                "kata_qemu_kvm_debug_arm64",
                "kata_qemu_tcg_normal_arm64",
                "kata_qemu_tcg_debug_arm64",
                "kata_openvmm_normal_arm64",
                "kata_openvmm_debug_arm64",
            ]
        );
        assert_eq!(cells[0].get("runtime"), None);
        assert_eq!(cells[5].get("accel"), None);

        let round_trip: AxisValues =
            serde_yaml_ng::from_str(&serde_yaml_ng::to_string(&a).unwrap()).unwrap();
        assert_eq!(expand(&round_trip, None).unwrap(), cells);
    }

    #[test]
    fn conditional_selectors_use_the_declared_domain_and_match_only_present_axes() {
        let a = axes(indoc! {"
            type:
              - container
              - kata:
                  runtime: [qemu]
              - vm:
                  runtime: [qemu, openvmm]
        "});
        let selected = selectors("include: [{runtime: openvmm}]");
        assert_eq!(
            coords(&expand(&a, Some(&selected)).unwrap()),
            ["vm_openvmm"]
        );
        let incompatible = selectors("include: [{type: kata, runtime: openvmm}]");
        assert!(matches!(
            expand(&a, Some(&incompatible)).unwrap_err(),
            ConfigError::EmptySelection
        ));
        let unknown = selectors("exclude: [{runtime: missing}]");
        assert!(matches!(
            expand(&a, Some(&unknown)).unwrap_err(),
            ConfigError::SelectorUnknownValue { .. }
        ));
    }

    #[test]
    fn invalid_recursive_declarations_are_rejected_before_selectors() {
        for yaml in [
            "type: [{kata: {runtime: []}}]",
            "type: [{kata: {}}]",
            "type: [kata, {kata: {runtime: [qemu]}}]",
            "type: [{kata: {type: [again]}}]",
            "type: [{kata: {runtime: [qemu]}}]\nruntime: [host]",
            "left: [{a: {runtime: [qemu]}}]\nright: [{b: {runtime: [openvmm]}}]",
        ] {
            let a = axes(yaml);
            let remove_all = selectors("exclude: [{}]");
            let err = expand(&a, Some(&remove_all)).unwrap_err();
            assert!(
                matches!(
                    err,
                    ConfigError::InvalidMatrix { .. } | ConfigError::EmptyAxis { .. }
                ),
                "{yaml}: {err:?}"
            );
        }
    }

    #[test]
    fn duplicate_axes_and_malformed_branches_do_not_deserialize() {
        for yaml in [
            "type: [a]\ntype: [b]",
            "type: [{kata: {runtime: [qemu], runtime: [openvmm]}}]",
            "type: [{kata: {runtime: [qemu]}, vm: {runtime: [openvmm]}}]",
            "type: [{}]",
            "type: [{kata: [qemu]}]",
        ] {
            serde_yaml_ng::from_str::<AxisValues>(yaml).unwrap_err();
        }
    }

    #[test]
    fn non_string_leaf_labels_report_how_to_quote_them() {
        for yaml in [
            "release: [3.0]",
            "mode: [true]",
            "label: [null]",
            "revision: [0x10, 1e2]",
            "type: [{kata: {release: [3.0]}}]",
        ] {
            let error = serde_yaml_ng::from_str::<AxisValues>(yaml).unwrap_err();
            assert!(error.to_string().contains("quote"), "{yaml}: {error}");
        }
        let quoted = axes("release: ['3.0', 'true', 'null', '0x10', '1e2']");
        assert_eq!(
            coords(&expand(&quoted, None).unwrap()),
            ["3.0", "true", "null", "0x10", "1e2"]
        );
    }
}
