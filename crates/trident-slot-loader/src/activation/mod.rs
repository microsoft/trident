//! Activation planning, orchestration and the runtime transaction boundary.
//!
//! Planning/preflight precede all mutations. Validated mounts precede native links; the lowerdir
//! handoff is published last. Until that succeeds, only this invocation's resources are rolled back.
//! Successful mounts intentionally outlive the process so Bootengine can consume their paths.

use anyhow::Error;
use log::info;

use crate::{
    context::{ConfextMode, LoaderContext},
    diagnostics,
    platform::{ImageMounter, System},
    recovery,
};

mod manifest;
mod mounts;
mod plan;
mod publication;

use manifest::Manifest;
use plan::Plan;

/// Prepares the selected slot for the remainder of initrd boot.
///
/// The slot directory and every selected image must already exist. On failure
/// before handoff, resources created by this invocation are rolled back. After
/// handoff commits, mounts and links remain live; marker cleanup failure is
/// returned without tearing them down. Production always uses [`System`];
/// dependency injection remains private to this module.
pub(super) fn run(context: &LoaderContext, mode: ConfextMode) -> Result<(), Error> {
    run_inner(context, mode, &System)
}

/// Runs activation with an injected mount adapter for deterministic tests.
fn run_inner(
    context: &LoaderContext,
    mode: ConfextMode,
    mounter: &impl ImageMounter,
) -> Result<(), Error> {
    let manifest = diagnostics::run_phase("manifest", || Manifest::read(context))?;

    let plan = diagnostics::run_phase("selection", || Plan::build(context, &manifest, mode))?;
    let slot = context.active_slot_name();

    info!(
        "event=plan_ready slot={slot} confext_mode={mode} symlink_count={} mount_count={}",
        plan.link_count(),
        plan.mount_count()
    );

    plan.activate(mounter)?;

    // Publication is already committed to /run. Marker failure still fails the unit, but must not
    // tear down published lowerdirs behind a consumer; root setup must require unit success.
    diagnostics::run_phase("pending_marker", || recovery::clear_pending(context))?;
    info!("event=loader_ready slot={slot} native_merge=not_performed");
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    use std::{
        cell::RefCell,
        fs,
        os::unix::fs as unix_fs,
        panic::{self, AssertUnwindSafe},
        path::{Path, PathBuf},
    };

    use anyhow::bail;
    use tempfile::TempDir;

    use crate::{
        constants::SLOT_LOADER_MANIFEST_FILENAME,
        context::{ActiveSlot, LoaderPaths},
    };

    struct MockMounter {
        mounted: RefCell<Vec<PathBuf>>,
        unmounted: RefCell<Vec<PathBuf>>,
        fail_mount: Option<&'static str>,
        panic_mount: Option<&'static str>,
        fail_unmount: bool,
        fail_output: Option<PathBuf>,
    }

    impl MockMounter {
        fn new() -> Self {
            Self {
                mounted: RefCell::new(Vec::new()),
                unmounted: RefCell::new(Vec::new()),
                fail_mount: None,
                panic_mount: None,
                fail_unmount: false,
                fail_output: None,
            }
        }
    }

    impl ImageMounter for MockMounter {
        fn mount(&self, image: &Path, target: &Path) -> Result<(), Error> {
            let name = image.file_stem().unwrap().to_str().unwrap();
            self.mounted.borrow_mut().push(target.into());
            assert_ne!(self.panic_mount, Some(name), "injected mount panic");
            if self.fail_mount == Some(name) {
                bail!("injected mount error");
            }

            let release = target.join("etc/extension-release.d");
            fs::create_dir_all(&release)?;
            fs::write(
                release.join(format!("extension-release.{name}")),
                fs::read(image)?,
            )?;

            if let Some(output) = &self.fail_output {
                fs::create_dir_all(output)?;
            }

            Ok(())
        }

        fn unmount(&self, target: &Path) -> Result<(), Error> {
            self.unmounted.borrow_mut().push(target.into());
            if self.fail_unmount {
                bail!("injected unmount error");
            }

            let etc = target.join("etc");
            if etc.exists() {
                fs::remove_dir_all(etc)?;
            }

            Ok(())
        }
    }

    fn setup(active_slot: ActiveSlot) -> (TempDir, LoaderContext) {
        let temporary = tempfile::tempdir().unwrap();
        let paths = LoaderPaths::new(
            temporary.path().join("sysroot"),
            temporary.path().join("run"),
            "/var/lib/aclslot".into(),
        )
        .unwrap();

        for slot in ["a", "b"] {
            for kind in ["sysexts", "confexts"] {
                fs::create_dir_all(paths.store().join(slot).join(kind)).unwrap();
            }
        }

        fs::create_dir_all(paths.sysroot().join("usr/lib")).unwrap();
        fs::write(
            paths.sysroot().join("usr/lib/os-release"),
            "ID=acl\nVERSION_ID=3.0\n",
        )
        .unwrap();

        (temporary, LoaderContext::new(paths, active_slot))
    }

    fn manifest(context: &LoaderContext, json: &str) {
        fs::write(context.slot_dir().join(SLOT_LOADER_MANIFEST_FILENAME), json).unwrap();
    }

    fn image(context: &LoaderContext, kind: &str, name: &str) -> PathBuf {
        let path = context.slot_dir().join(kind).join(format!("{name}.raw"));

        fs::write(&path, "ID=acl\nVERSION_ID=3.0\nCONFEXT_ID=defaults\n").unwrap();
        path
    }

    #[test]
    fn native_backend_selects_only_listed_images_and_never_calls_the_mounter() {
        struct NoMounts;
        impl ImageMounter for NoMounts {
            fn mount(&self, _: &Path, _: &Path) -> Result<(), Error> {
                panic!("native backend attempted a mount")
            }

            fn unmount(&self, _: &Path) -> Result<(), Error> {
                panic!("native backend attempted an unmount")
            }
        }

        for slot in [ActiveSlot::A, ActiveSlot::B] {
            let (_temporary, context) = setup(slot);
            image(&context, "sysexts", "runtime");
            image(&context, "sysexts", "unlisted");
            image(&context, "confexts", "defaults");
            fs::create_dir_all(context.runtime().join("extensions")).unwrap();
            fs::write(
                context.runtime().join("extensions/operator.raw"),
                "unrelated",
            )
            .unwrap();
            manifest(
                &context,
                r#"{"version":1,"sysexts":[{"name":"runtime"}],"confexts":[{"name":"defaults"}]}"#,
            );

            fs::create_dir_all(context.lowerdirs().parent().unwrap()).unwrap();
            fs::write(
                context.lowerdirs(),
                context.mount_root().join("b/stale/etc").to_str().unwrap(),
            )
            .unwrap();

            run_inner(&context, ConfextMode::Systemd, &NoMounts).unwrap();
            run_inner(&context, ConfextMode::Systemd, &NoMounts).unwrap();
            for (native, kind, name) in [
                ("extensions", "sysexts", "runtime"),
                ("confexts", "confexts", "defaults"),
            ] {
                assert_eq!(
                    fs::read_link(context.runtime().join(native).join(format!("{name}.raw")))
                        .unwrap(),
                    context
                        .host_store()
                        .join(context.active_slot_name())
                        .join(kind)
                        .join(format!("{name}.raw"))
                );
            }

            assert!(
                fs::symlink_metadata(context.runtime().join("extensions/unlisted.raw")).is_err()
            );

            assert_eq!(
                fs::read_to_string(context.runtime().join("extensions/operator.raw")).unwrap(),
                "unrelated"
            );

            assert!(!context.lowerdirs().exists());
        }
    }

    #[test]
    fn bad_inputs_and_output_conflicts_fail_before_mounting_or_publishing() {
        for failure in ["missing", "symlink", "collision", "output"] {
            let (_temporary, context) = setup(ActiveSlot::A);
            let mounter = MockMounter::new();
            manifest(
                &context,
                r#"{"version":1,"sysexts":[{"name":"runtime"}],"confexts":[{"name":"defaults"}]}"#,
            );

            image(&context, "sysexts", "runtime");
            match failure {
                "missing" => {}
                "symlink" => unix_fs::symlink(
                    "../sysexts/runtime.raw",
                    context.store().join("a/confexts/defaults.raw"),
                )
                .unwrap(),
                _ => {
                    image(&context, "confexts", "defaults");
                    if failure == "collision" {
                        fs::create_dir_all(context.runtime().join("extensions")).unwrap();
                        fs::write(
                            context.runtime().join("extensions/runtime.raw"),
                            "unrelated",
                        )
                        .unwrap();
                    } else {
                        fs::create_dir_all(context.lowerdirs()).unwrap();
                    }
                }
            }

            run_inner(&context, ConfextMode::Overlay, &mounter).unwrap_err();
            assert!(mounter.mounted.borrow().is_empty());
        }
    }

    #[test]
    fn overlay_publishes_manifest_order_after_validation() {
        let (_temporary, context) = setup(ActiveSlot::A);
        let mounter = MockMounter::new();
        image(&context, "confexts", "z-high");
        image(&context, "confexts", "a-low");
        manifest(
            &context,
            r#"{"version":1,"confexts":[{"name":"z-high"},{"name":"a-low"}]}"#,
        );

        run_inner(&context, ConfextMode::Overlay, &mounter).unwrap();
        let prefix = context.mount_root().join(context.active_slot_name());
        assert_eq!(
            fs::read_to_string(context.lowerdirs()).unwrap(),
            format!(
                "{}:{}",
                prefix.join("z-high/etc").display(),
                prefix.join("a-low/etc").display()
            )
        );

        assert!(!context.runtime().join("confexts").exists());
        assert_eq!(mounter.mounted.borrow().len(), 2);
        assert!(mounter.unmounted.borrow().is_empty());
        for mount in mounter.mounted.borrow().iter() {
            assert!(mount.exists());
        }
    }

    #[test]
    fn failed_mount_validation_or_output_rolls_back_but_preserves_the_pending_marker() {
        for failure in ["mount", "compatibility", "publication"] {
            let (_temporary, context) = setup(ActiveSlot::A);
            let mut mounter = MockMounter::new();
            image(&context, "sysexts", "runtime");
            image(&context, "confexts", "first");
            let last = image(&context, "confexts", "last");
            manifest(
                &context,
                r#"{"version":1,"sysexts":[{"name":"runtime"}],"confexts":[{"name":"first"},{"name":"last"}]}"#,
            );

            let pending = context.slot_dir().join("slot-loader.pending");
            fs::write(&pending, "").unwrap();
            match failure {
                "mount" => mounter.fail_mount = Some("last"),
                "compatibility" => fs::write(last, "ID=wrong\nCONFEXT_ID=defaults").unwrap(),
                _ => mounter.fail_output = Some(context.lowerdirs()),
            }

            run_inner(&context, ConfextMode::Overlay, &mounter).unwrap_err();
            assert!(
                fs::symlink_metadata(context.runtime().join("extensions/runtime.raw")).is_err()
            );

            assert!(!context.lowerdirs().is_file());
            assert!(pending.is_file());
            assert_eq!(mounter.unmounted.borrow().len(), 2);
            assert_eq!(
                mounter
                    .unmounted
                    .borrow()
                    .first()
                    .unwrap()
                    .file_name()
                    .unwrap(),
                "last"
            );

            for mount in mounter.mounted.borrow().iter() {
                assert!(!mount.exists());
            }
        }
    }

    #[test]
    fn incomplete_cleanup_is_reported_without_hiding_the_activation_error() {
        let (_temporary, context) = setup(ActiveSlot::A);
        let mut mounter = MockMounter::new();
        image(&context, "confexts", "first");
        image(&context, "confexts", "last");
        manifest(
            &context,
            r#"{"version":1,"confexts":[{"name":"first"},{"name":"last"}]}"#,
        );

        mounter.fail_mount = Some("last");
        mounter.fail_unmount = true;
        let error = run_inner(&context, ConfextMode::Overlay, &mounter).unwrap_err();
        let chain = format!("{error:#}");
        assert!(
            chain.contains("injected mount error") && chain.contains("injected unmount error"),
            "{chain}"
        );

        assert_eq!(mounter.unmounted.borrow().len(), 2);
        assert!(!context.lowerdirs().exists());
    }

    #[test]
    fn unwinding_also_cleans_attempted_mounts_without_publishing_a_handoff() {
        let (_temporary, context) = setup(ActiveSlot::A);
        let mut mounter = MockMounter::new();
        image(&context, "confexts", "first");
        image(&context, "confexts", "last");
        manifest(
            &context,
            r#"{"version":1,"confexts":[{"name":"first"},{"name":"last"}]}"#,
        );

        mounter.panic_mount = Some("last");
        let result = panic::catch_unwind(AssertUnwindSafe(|| {
            run_inner(&context, ConfextMode::Overlay, &mounter).unwrap();
        }));

        assert!(result.is_err());
        assert_eq!(mounter.unmounted.borrow().len(), 2);
        assert!(!context.lowerdirs().exists());
        for mount in mounter.mounted.borrow().iter() {
            assert!(!mount.exists());
        }
    }

    #[test]
    fn empty_manifest_is_a_runtime_noop_but_clears_its_pending_marker() {
        let (_temporary, context) = setup(ActiveSlot::A);
        let mounter = MockMounter::new();
        manifest(&context, r#"{"version":1}"#);
        let pending = context.slot_dir().join("slot-loader.pending");
        fs::write(&pending, "").unwrap();
        run_inner(&context, ConfextMode::Overlay, &mounter).unwrap();
        assert!(!context.runtime().exists());
        assert!(!pending.exists());
    }

    #[test]
    fn link_only_empty_manifest_removes_an_owned_stale_handoff() {
        let (_temporary, context) = setup(ActiveSlot::A);
        let mounter = MockMounter::new();
        manifest(&context, r#"{"version":1}"#);
        fs::create_dir_all(context.lowerdirs().parent().unwrap()).unwrap();
        fs::write(
            context.lowerdirs(),
            context.mount_root().join("b/old/etc").to_str().unwrap(),
        )
        .unwrap();

        run_inner(&context, ConfextMode::Systemd, &mounter).unwrap();
        assert!(!context.lowerdirs().exists());
        assert!(mounter.mounted.borrow().is_empty());
    }

    #[test]
    fn marker_cleanup_failure_does_not_tear_down_committed_resources() {
        let (_temporary, context) = setup(ActiveSlot::A);
        let mounter = MockMounter::new();
        image(&context, "sysexts", "runtime");
        manifest(&context, r#"{"version":1,"sysexts":[{"name":"runtime"}]}"#);

        unix_fs::symlink(
            SLOT_LOADER_MANIFEST_FILENAME,
            context.slot_dir().join("slot-loader.pending"),
        )
        .unwrap();

        run_inner(&context, ConfextMode::Overlay, &mounter).unwrap_err();
        assert!(fs::read_link(context.runtime().join("extensions/runtime.raw")).is_ok());
        assert!(mounter.unmounted.borrow().is_empty());
    }
}
