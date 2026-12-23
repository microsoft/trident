//! Image, fragment and output skip selection. No Docker or network.

use std::{fs, path::Path};

use assert_cmd::Command;
use predicates::prelude::*;
use tempfile::TempDir;

fn tailor() -> Command {
    Command::cargo_bin("tailor").unwrap()
}

fn tailor_in(dir: &Path) -> Command {
    let mut cmd = tailor();
    cmd.current_dir(dir);
    cmd
}

/// A scaffolded workspace (`gadget`, 4 cells) plus an experimental `exp` image marked `skip: true`.
fn workspace_with_skip() -> TempDir {
    let tmp = TempDir::new().unwrap();
    tailor_in(tmp.path())
        .args(["init", "gadget", "advanced"])
        .assert()
        .success();
    let exp = tmp.path().join("exp");
    fs::create_dir_all(&exp).unwrap();
    fs::write(
        exp.join("image.yaml"),
        "name: exp\nskip: true\nbase: { path: ./base.raw }\noutputs: [{ format: cosi }]\nconfig: {}\n",
    )
    .unwrap();
    tmp
}

#[test]
fn bulk_selection_skips_a_skip_image() {
    let ws = workspace_with_skip();
    // No image named ⇒ bulk selection ⇒ the skip image is omitted, the normal one is present.
    tailor_in(ws.path())
        .arg("slugs")
        .assert()
        .success()
        .stdout(predicate::str::contains("gadget_").and(predicate::str::contains("exp_").not()));
}

#[test]
fn naming_a_skip_image_builds_it() {
    let ws = workspace_with_skip();
    // Explicitly naming the skip image overrides the skip.
    tailor_in(ws.path())
        .args(["slugs", "exp"])
        .assert()
        .success()
        .stdout(predicate::str::contains("exp_"));
}

#[test]
fn list_marks_a_skip_image() {
    let ws = workspace_with_skip();
    tailor_in(ws.path())
        .arg("list")
        .assert()
        .success()
        .stdout(predicate::str::contains("exp").and(predicate::str::contains("(skip)")));
}

// ───────────────────────────── fragment/value-level skip ─────────────────────────────

/// A 4-cell matrix workspace whose `variant=full` fragment is marked `skip: true`.
fn workspace_with_fragment_skip() -> TempDir {
    let tmp = TempDir::new().unwrap();
    tailor_in(tmp.path())
        .args(["init", "gadget", "advanced"])
        .assert()
        .success();
    let frag = tmp.path().join("gadget/by-variant/full.yaml");
    let orig = fs::read_to_string(&frag).unwrap();
    fs::write(&frag, format!("skip: true\n{orig}")).unwrap();
    tmp
}

#[test]
fn fragment_skip_drops_matching_cells_in_bulk() {
    let ws = workspace_with_fragment_skip();
    tailor_in(ws.path()).arg("slugs").assert().success().stdout(
        predicate::str::contains("gadget_minimal_").and(predicate::str::contains("full").not()),
    );
}

#[test]
fn pinning_the_skip_value_keeps_the_cells() {
    let ws = workspace_with_fragment_skip();
    tailor_in(ws.path())
        .args(["slugs", "-s", "variant=full"])
        .assert()
        .success()
        .stdout(predicate::str::contains("gadget_full_"));
}

#[test]
fn a_non_pinning_selector_does_not_resurrect_skip_cells() {
    // `-s arch=amd64` matches the skipped cells but does not pin `variant=full`, so they stay dropped.
    let ws = workspace_with_fragment_skip();
    tailor_in(ws.path())
        .args(["slugs", "-s", "arch=amd64"])
        .assert()
        .success()
        .stdout(
            predicate::str::contains("gadget_minimal_amd64")
                .and(predicate::str::contains("full").not()),
        );
}

#[test]
fn removed_inline_fragment_api_is_rejected() {
    let ws = workspace_with_fragment_skip();
    let path = ws.path().join("gadget/image.yaml");
    let original = fs::read_to_string(&path).unwrap();
    fs::write(&path, format!("{original}\nfragments: []\n")).unwrap();
    tailor_in(ws.path())
        .arg("slugs")
        .assert()
        .failure()
        .stderr(predicate::str::contains("unknown field `fragments`"));
}

#[test]
fn naming_a_skip_cell_keeps_it() {
    let ws = workspace_with_fragment_skip();
    tailor_in(ws.path())
        .args(["slugs", "--cell", "gadget_full_amd64_cosi"])
        .assert()
        .success()
        .stdout(predicate::str::contains("gadget_full_amd64_cosi"));
}

fn workspace_with_output_skip() -> TempDir {
    let tmp = TempDir::new().unwrap();
    fs::write(
        tmp.path().join("tailor.yaml"),
        "schemaVersion: 1\ntoolchains:\n  default: ic\n  entries:\n    - name: ic\n      container: registry.example/ic\n",
    )
    .unwrap();
    let image = tmp.path().join("gadget");
    fs::create_dir(&image).unwrap();
    fs::write(
        image.join("image.yaml"),
        "name: gadget\nbase: {path: ./base.raw}\nmatrix:\n  channel: [stable, edge]\n\
         outputs:\n  - format: cosi\n  - format: vhd\n    skip: true\nconfig: {}\n",
    )
    .unwrap();
    tmp
}

#[test]
fn output_skip_is_shared_by_default_and_exact_cell_selection() {
    let ws = workspace_with_output_skip();
    for args in [
        vec!["slugs"],
        vec!["slugs", "gadget"],
        vec!["matrix", "gadget", "--format", "slugs"],
        vec!["slugs", "gadget", "-s", "channel=stable"],
        vec!["build", "--dry-run"],
        vec!["build", "gadget", "--dry-run"],
    ] {
        tailor_in(ws.path()).args(args).assert().success().stdout(
            predicate::str::contains("gadget_stable_amd64_cosi")
                .and(predicate::str::contains("_vhd").not()),
        );
    }
    for args in [
        vec!["slugs", "gadget", "--cell", "gadget_edge_amd64_vhd"],
        vec!["matrix", "gadget", "--cell", "gadget_edge_amd64_vhd"],
        vec![
            "build",
            "gadget",
            "--cell",
            "gadget_edge_amd64_vhd",
            "--dry-run",
        ],
        vec!["build", "gadget_edge_amd64_vhd", "--dry-run"],
    ] {
        tailor_in(ws.path()).args(args).assert().success().stdout(
            predicate::str::contains("gadget_edge_amd64_vhd")
                .and(predicate::str::contains("_cosi").not())
                .and(predicate::str::contains("gadget_stable_").not()),
        );
    }
    for args in [
        vec!["validate", "gadget"],
        vec!["validate", "gadget", "--cell", "gadget_edge_amd64_vhd"],
    ] {
        let count = if args.len() == 2 { 2 } else { 1 };
        tailor_in(ws.path())
            .args(args)
            .assert()
            .success()
            .stdout(predicate::str::contains(format!("{count} cell(s) valid")));
    }
    for args in [
        vec!["slugs", "gadget", "--cell", "gadget_typo_amd64_vhd"],
        vec!["build", "gadget", "-s", "unknown=value", "--dry-run"],
    ] {
        tailor_in(ws.path()).args(args).assert().code(2);
    }
}

#[test]
fn output_skip_is_retained_by_render_and_export() {
    let ws = workspace_with_output_skip();
    tailor_in(ws.path())
        .args(["render", "gadget"])
        .assert()
        .success()
        .stdout(predicate::str::contains("_vhd").not());
    let rendered = ws.path().join("gadget/.rendered");
    assert!(rendered.join("gadget_stable_amd64_cosi.yaml").exists());
    assert!(!rendered.join("gadget_edge_amd64_vhd.yaml").exists());
    for extra in [vec![], vec!["--cell", "gadget_edge_amd64_vhd"]] {
        tailor_in(ws.path())
            .args(["export", "gadget", "--output-dir", "exported"])
            .args(&extra)
            .assert()
            .success();
        let files = fs::read_dir(ws.path().join("exported"))
            .unwrap()
            .map(|entry| entry.unwrap().file_name().to_string_lossy().into_owned())
            .collect::<Vec<_>>();
        if extra.is_empty() {
            assert_eq!(files.len(), 2);
            assert!(files.iter().all(|name| name.ends_with("_cosi.yaml")));
        } else {
            assert_eq!(files, ["gadget_edge_amd64_vhd.yaml"]);
        }
    }
}

#[test]
fn fragment_opt_in_does_not_opt_in_skipped_outputs() {
    let ws = workspace_with_output_skip();
    let fragments = ws.path().join("gadget/by-channel");
    fs::create_dir(&fragments).unwrap();
    fs::write(fragments.join("edge.yaml"), "skip: true\n").unwrap();
    for (extra, expected) in [
        (vec![], "gadget_stable_amd64_cosi\n"),
        (vec!["-s", "channel=edge"], "gadget_edge_amd64_cosi\n"),
        (
            vec!["--cell", "gadget_edge_amd64_vhd"],
            "gadget_edge_amd64_vhd\n",
        ),
    ] {
        tailor_in(ws.path())
            .args(["slugs", "gadget"])
            .args(extra)
            .assert()
            .success()
            .stdout(expected);
    }
}

#[test]
fn paired_dependencies_opt_in_skipped_outputs_but_order_only_dependencies_do_not() {
    let ws = workspace_with_output_skip();
    let image = ws.path().join("gadget/image.yaml");
    let original = fs::read_to_string(&image).unwrap();
    fs::write(&image, format!("skip: true\n{original}")).unwrap();
    let fragments = ws.path().join("gadget/by-channel");
    fs::create_dir(&fragments).unwrap();
    fs::write(fragments.join("edge.yaml"), "skip: true\n").unwrap();
    let consumer = ws.path().join("consumer");
    fs::create_dir(&consumer).unwrap();
    for (definition, producer) in [
        (
            "base: {image: gadget, output: vhd, cell: {channel: edge}}\nconfig: {}\n",
            "gadget_edge_amd64_vhd",
        ),
        (
            concat!(
                "base: {path: ./base.raw}\ninputs:\n",
                "  - name: disk\n    image: gadget\n    output: vhd\n",
                "    cell: {channel: edge}\nconfig:\n  os:\n    additionalFiles:\n",
                "      - source: '${inputs.disk}'\n        destination: /payload.vhd\n",
            ),
            "gadget_edge_amd64_vhd",
        ),
        (
            "base: {path: ./base.raw}\ndependsOn: [gadget]\nconfig: {}\n",
            "gadget_stable_amd64_cosi",
        ),
    ] {
        fs::write(
            consumer.join("image.yaml"),
            format!("name: consumer\n{definition}"),
        )
        .unwrap();
        let output = tailor_in(ws.path())
            .args(["build", "consumer", "--dry-run"])
            .assert()
            .success()
            .get_output()
            .stdout
            .clone();
        let output = String::from_utf8(output).unwrap();
        assert_eq!(output.matches("docker run").count(), 2, "{output}");
        assert!(
            output.find(producer).unwrap() < output.find("consumer_amd64_cosi").unwrap(),
            "{output}"
        );
        for excluded in [
            "gadget_stable_amd64_cosi",
            "gadget_edge_amd64_cosi",
            "gadget_stable_amd64_vhd",
            "gadget_edge_amd64_vhd",
        ] {
            if excluded != producer {
                assert!(!output.contains(excluded), "{output}");
            }
        }
    }
    fs::write(
        consumer.join("image.yaml"),
        "name: consumer\nbase: {image: gadget, output: qcow2}\nconfig: {}\n",
    )
    .unwrap();
    tailor_in(ws.path())
        .args(["build", "consumer", "--dry-run"])
        .assert()
        .code(2)
        .stderr(predicate::str::contains("qcow2"));
}

#[test]
fn output_skips_work_in_workspace_defaults_and_fragments() {
    for in_defaults in [true, false] {
        let ws = workspace_with_output_skip();
        let image = ws.path().join("gadget/image.yaml");
        let original = fs::read_to_string(&image).unwrap();
        let outputs = "outputs:\n  - format: cosi\n  - format: vhd\n    skip: true\n";
        assert!(original.contains(outputs));
        if in_defaults {
            fs::write(&image, original.replace(outputs, "")).unwrap();
            let manifest = ws.path().join("tailor.yaml");
            let original = fs::read_to_string(&manifest).unwrap();
            fs::write(
                manifest,
                format!("{original}defaults:\n  outputs:\n    - format: cosi\n      skip: false\n    - format: vhd\n      skip: true\n"),
            )
            .unwrap();
        } else {
            fs::write(
                &image,
                original.replace(outputs, "outputs: [{format: cosi}]\n"),
            )
            .unwrap();
            let fragments = ws.path().join("gadget/by-channel");
            fs::create_dir(&fragments).unwrap();
            fs::write(
                fragments.join("edge.yaml"),
                "outputs: [{format: vhd, skip: true}]\n",
            )
            .unwrap();
        }
        tailor_in(ws.path())
            .args(["slugs", "gadget"])
            .assert()
            .success()
            .stdout("gadget_stable_amd64_cosi\ngadget_edge_amd64_cosi\n");
        tailor_in(ws.path())
            .args(["slugs", "gadget", "--cell", "gadget_edge_amd64_vhd"])
            .assert()
            .success()
            .stdout("gadget_edge_amd64_vhd\n");
    }
}
