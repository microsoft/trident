use std::{
    collections::{BTreeMap, BTreeSet},
    sync::Arc,
};

use tailor_config::{Arch, AxisTuple, ConfigError, expand};

use crate::{Cell, CoreError, Target, orchestrator};

const SLUG_SEPARATOR: char = '_';

/// Reject selections whose cells would share an artifact/stamp identity.
pub fn validate_selection<'a>(cells: impl IntoIterator<Item = &'a Cell>) -> Result<(), CoreError> {
    let mut owners = BTreeMap::new();
    for cell in cells {
        if let Some(first) = owners.insert(cell.slug.as_ref(), cell.target.name()) {
            return Err(CoreError::AmbiguousCellSlug {
                slug: cell.slug.to_string(),
                first: first.to_owned(),
                second: cell.target.name().to_owned(),
            });
        }
    }
    Ok(())
}

/// Resolve exact cells, including skipped cells, with unambiguous image ownership.
pub fn resolve_cells(slugs: &[String], members: &[Arc<Target>]) -> Result<Vec<Cell>, CoreError> {
    let requested: BTreeSet<&str> = slugs.iter().map(String::as_str).collect();
    let mut found: BTreeMap<String, Cell> = BTreeMap::new();
    for target in members {
        if !possible_owner(target, &requested)? {
            continue;
        }
        for cell in orchestrator::cells(target)? {
            if !requested.contains(cell.slug.as_ref()) {
                continue;
            }
            if let Some(previous) = found.get(cell.slug.as_ref()) {
                return Err(CoreError::AmbiguousCellSlug {
                    slug: cell.slug.to_string(),
                    first: previous.target.name().to_owned(),
                    second: target.name().to_owned(),
                });
            }
            found.insert(cell.slug.to_string(), cell);
        }
    }
    for slug in requested {
        if !found.contains_key(slug) {
            return Err(CoreError::UnknownCellSlug {
                slug: slug.to_owned(),
            });
        }
    }
    Ok(found.into_values().collect())
}

fn possible_owner(target: &Target, requested: &BTreeSet<&str>) -> Result<bool, CoreError> {
    let coordinates: Vec<&str> = requested
        .iter()
        .filter_map(|slug| {
            let suffix = slug
                .strip_prefix(target.name())?
                .strip_prefix(SLUG_SEPARATOR)?;
            let (coordinate, format) = suffix.rsplit_once(SLUG_SEPARATOR)?;
            (!format.is_empty()).then_some(coordinate)
        })
        .collect();
    if coordinates.is_empty() {
        return Ok(false);
    }
    let tuples = if let Some(matrix) = &target.definition.matrix {
        match expand(matrix, target.definition.selectors.as_ref()) {
            Ok(tuples) => tuples,
            Err(ConfigError::EmptySelection) => return Ok(false),
            Err(error) => return Err(error.into()),
        }
    } else {
        vec![AxisTuple { values: Vec::new() }]
    };
    Ok(tuples.iter().any(|tuple| {
        let coordinate = tuple.coordinate();
        if tuple.get("arch").is_some() {
            return coordinates.contains(&coordinate.as_str());
        }
        [Arch::Amd64, Arch::Arm64].iter().any(|arch| {
            let with_arch = if coordinate.is_empty() {
                arch.to_string()
            } else {
                format!("{coordinate}_{arch}")
            };
            coordinates.contains(&with_arch.as_str())
        })
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    use std::{fs, path::Path};

    use tempfile::TempDir;

    use tailor_config::{BaseImageCatalogue, OutputArtifactsPolicy, load_image};

    fn target(root: &Path, name: &str, body: &str) -> Arc<Target> {
        let dir = root.join(name);
        fs::create_dir_all(&dir).unwrap();
        fs::write(
            dir.join("image.yaml"),
            format!("name: {name}\noutputs: [{{format: cosi}}]\n{body}"),
        )
        .unwrap();
        Arc::new(Target {
            definition: load_image(dir.join("image.yaml")).unwrap(),
            dir,
            default_outputs: Vec::new(),
            output_artifacts: OutputArtifactsPolicy::default(),
            root: root.to_path_buf(),
            base_images: BaseImageCatalogue::default(),
            tools_dir_sources: Vec::new(),
        })
    }

    #[test]
    fn exact_lookup_handles_conditional_arch_without_rendering_unrelated_images() {
        let root = TempDir::new().unwrap();
        let shadow = target(
            root.path(),
            "app_kata",
            "skip: true\nmatrix: {channel: [other]}\nbase: {ref: missing}",
        );
        let app = target(
            root.path(),
            "app",
            "skip: true\nmatrix: {type: [container, {kata: {runtime: [{qemu: {arch: [arm64]}}, openvmm]}}]}\nbase: {path: base.raw}",
        );
        let requested: Vec<String> = [
            "app_container_amd64_cosi",
            "app_kata_qemu_arm64_cosi",
            "app_kata_openvmm_amd64_cosi",
        ]
        .into_iter()
        .map(str::to_owned)
        .collect();
        let found = resolve_cells(&requested, &[shadow, app]).unwrap();
        assert_eq!(found.len(), 3);
        assert!(found.iter().all(|cell| cell.target.name() == "app"));
        let container = found
            .iter()
            .find(|cell| cell.axes["type"] == "container")
            .unwrap();
        assert!(!container.axes.contains_key("runtime"));
    }

    #[test]
    fn exact_lookup_rejects_cross_image_and_intra_image_slug_collisions() {
        let root = TempDir::new().unwrap();
        let app = target(
            root.path(),
            "app",
            "matrix: {variant: [x]}\nbase: {path: base.raw}",
        );
        let alias = target(root.path(), "app_x", "base: {path: base.raw}");
        let mut bulk = orchestrator::cells(&app).unwrap();
        bulk.extend(orchestrator::cells(&alias).unwrap());
        let error = validate_selection(&bulk).unwrap_err();
        assert!(
            matches!(error, CoreError::AmbiguousCellSlug { .. }),
            "{error:?}"
        );
        let error = resolve_cells(&["app_x_amd64_cosi".to_owned()], &[app, alias]).unwrap_err();
        assert!(
            matches!(error, CoreError::AmbiguousCellSlug { .. }),
            "{error:?}"
        );
        let tuples = target(
            root.path(),
            "tuples",
            "matrix: {left: [x_y, x], right: [z, y_z]}\nbase: {path: base.raw}",
        );
        let error = resolve_cells(&["tuples_x_y_z_amd64_cosi".to_owned()], &[tuples]).unwrap_err();
        assert!(
            matches!(error, CoreError::CellSlugCollision { .. }),
            "{error:?}"
        );
    }

    #[test]
    fn excluded_coordinates_cannot_claim_a_slug() {
        let root = TempDir::new().unwrap();
        let app = target(
            root.path(),
            "app",
            "matrix: {type: [{kata: {runtime: [qemu]}}]}\nbase: {path: base.raw}",
        );
        let excluded = target(
            root.path(),
            "app_kata",
            "matrix: {runtime: [qemu]}\nselectors: {exclude: [{runtime: qemu}]}\nbase: {ref: missing}",
        );
        let found =
            resolve_cells(&["app_kata_qemu_amd64_cosi".to_owned()], &[excluded, app]).unwrap();
        assert_eq!(found[0].target.name(), "app");
        let error = resolve_cells(&["unknown_amd64_cosi".to_owned()], &[]).unwrap_err();
        assert!(
            matches!(error, CoreError::UnknownCellSlug { .. }),
            "{error:?}"
        );
    }
}
