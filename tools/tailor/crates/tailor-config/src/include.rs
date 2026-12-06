//! Image-relative includes retain their existing path and one-level splice behavior.

use serde_yaml_ng::Value;

use crate::error::ConfigError;

#[cfg(test)]
use std::{fs, path::Path};

#[cfg(test)]
fn resolve_includes(value: &mut Value, root: &std::path::Path) -> Result<(), ConfigError> {
    let axes = std::collections::BTreeMap::new();
    crate::values::Resolver::new(
        root,
        &axes,
        None,
        "include",
        &indexmap::IndexMap::new(),
        &indexmap::IndexMap::new(),
    )?
    .resolve(value, "$")
}

pub(crate) fn select_node(
    mut value: Value,
    pointer: &str,
    target: &str,
) -> Result<Value, ConfigError> {
    if pointer.is_empty() {
        return Ok(value);
    }
    for encoded in pointer.strip_prefix('/').unwrap_or_default().split('/') {
        let mut key = String::new();
        let mut chars = encoded.chars();
        while let Some(character) = chars.next() {
            if character == '~' {
                key.push(match chars.next() {
                    Some('0') => '~',
                    Some('1') => '/',
                    _ => return Err(selector_error(target, "invalid JSON pointer escape")),
                });
            } else {
                key.push(character);
            }
        }
        let selected = match &value {
            Value::Mapping(map) => map.get(Value::String(key.clone())),
            Value::Sequence(items) => {
                if key.is_empty()
                    || (key.len() > 1 && key.starts_with('0'))
                    || !key.bytes().all(|b| b.is_ascii_digit())
                {
                    None
                } else {
                    key.parse::<usize>().ok().and_then(|index| items.get(index))
                }
            }
            _ => None,
        };
        value = selected
            .cloned()
            .ok_or_else(|| selector_error(target, "node does not exist"))?;
    }
    Ok(value)
}

fn selector_error(target: &str, detail: &str) -> ConfigError {
    ConfigError::InvalidField {
        slug: target.to_owned(),
        field: "$include",
        detail: detail.to_owned(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    use indoc::indoc;
    use tempfile::TempDir;

    fn write(dir: &Path, rel: &str, body: &str) {
        let path = dir.join(rel);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, body).unwrap();
    }

    #[test]
    fn node_selection_supports_escaped_keys_and_sequences() {
        let root = TempDir::new().unwrap();
        write(
            root.path(),
            "library.yaml",
            "'a/b':\n  '~key': [first, second]\n",
        );
        let mut value: Value =
            serde_yaml_ng::from_str("$include: library.yaml#/a~1b/~0key/1\n").unwrap();
        resolve_includes(&mut value, root.path()).unwrap();
        assert_eq!(value.as_str(), Some("second"));
        for pointer in ["/missing", "/a~2b", "/a~1b/~0key/01"] {
            let mut value: Value =
                serde_yaml_ng::from_str(&format!("$include: library.yaml#{pointer}\n")).unwrap();
            assert!(matches!(
                resolve_includes(&mut value, root.path()),
                Err(ConfigError::ValueReference { .. })
            ));
        }
    }

    #[test]
    fn different_nodes_in_one_library_can_include_each_other() {
        let root = TempDir::new().unwrap();
        write(
            root.path(),
            "library.yaml",
            "base: |\n  echo base\nselected:\n  $include: library.yaml#/base\nunused:\n  $include: missing.yaml\n",
        );
        let mut value: Value =
            serde_yaml_ng::from_str("$include: library.yaml#/selected\n").unwrap();
        resolve_includes(&mut value, root.path()).unwrap();
        assert_eq!(value.as_str(), Some("echo base\n"));
    }

    #[test]
    fn selected_node_cycles_are_detected_with_path_aliases() {
        let root = TempDir::new().unwrap();
        write(
            root.path(),
            "library.yaml",
            "a:\n  $include: ./library.yaml#/b\nb:\n  $include: library.yaml#/a\n",
        );
        let mut value: Value = serde_yaml_ng::from_str("$include: library.yaml#/a\n").unwrap();
        assert!(matches!(
            resolve_includes(&mut value, root.path()),
            Err(ConfigError::IncludeCycle { .. })
        ));
    }

    #[test]
    fn hash_characters_in_existing_filenames_remain_supported() {
        let root = TempDir::new().unwrap();
        write(root.path(), "library#v1.yaml", "value: old\n");
        let mut value: Value = serde_yaml_ng::from_str("$include: library#v1.yaml\n").unwrap();
        resolve_includes(&mut value, root.path()).unwrap();
        assert_eq!(value["value"].as_str(), Some("old"));
    }

    #[test]
    fn include_as_mapping_value_becomes_file_content() {
        let root = TempDir::new().unwrap();
        write(
            root.path(),
            "layouts/storage/grub.yaml",
            "bootType: efi\ndisks: []\n",
        );
        let mut value: Value = serde_yaml_ng::from_str(indoc! {"
            storage:
              $include: layouts/storage/grub.yaml
        "})
        .unwrap();
        resolve_includes(&mut value, root.path()).unwrap();
        assert_eq!(value["storage"]["bootType"].as_str(), Some("efi"));
        assert!(value["storage"]["disks"].is_sequence());
    }

    #[test]
    fn include_as_list_element_is_spliced() {
        let root = TempDir::new().unwrap();
        write(root.path(), "shared/files.yaml", "- a\n- b\n");
        let mut value: Value = serde_yaml_ng::from_str(indoc! {"
            items:
              - first
              - $include: shared/files.yaml
              - last
        "})
        .unwrap();
        resolve_includes(&mut value, root.path()).unwrap();
        let items: Vec<&str> = value["items"]
            .as_sequence()
            .unwrap()
            .iter()
            .filter_map(Value::as_str)
            .collect();
        assert_eq!(items, ["first", "a", "b", "last"]);
    }

    #[test]
    fn nested_includes_resolve_recursively() {
        let root = TempDir::new().unwrap();
        write(root.path(), "a.yaml", "inner:\n  $include: b.yaml\n");
        write(root.path(), "b.yaml", "leaf: 1\n");
        let mut value: Value = serde_yaml_ng::from_str("outer:\n  $include: a.yaml\n").unwrap();
        resolve_includes(&mut value, root.path()).unwrap();
        assert_eq!(value["outer"]["inner"]["leaf"].as_i64(), Some(1));
    }

    #[test]
    fn include_cycle_is_detected() {
        let root = TempDir::new().unwrap();
        write(root.path(), "a.yaml", "$include: b.yaml\n");
        write(root.path(), "b.yaml", "$include: a.yaml\n");
        let mut value: Value = serde_yaml_ng::from_str("x:\n  $include: a.yaml\n").unwrap();
        let err = resolve_includes(&mut value, root.path()).unwrap_err();
        assert!(
            matches!(err, ConfigError::IncludeCycle { .. }),
            "got {err:?}"
        );
    }

    #[test]
    fn include_with_siblings_is_rejected() {
        let root = TempDir::new().unwrap();
        write(root.path(), "x.yaml", "k: v\n");
        let mut value: Value =
            serde_yaml_ng::from_str("storage:\n  $include: x.yaml\n  extra: 1\n").unwrap();
        let err = resolve_includes(&mut value, root.path()).unwrap_err();
        assert!(
            matches!(err, ConfigError::DirectiveNotSole { .. }),
            "got {err:?}"
        );
    }
}
