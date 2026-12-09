//! Activation planning, orchestration and the runtime transaction boundary.
//!
//! Planning/preflight precede all mutations. Validated mounts precede native links; the lowerdir
//! handoff is published last. Until that succeeds, only this invocation's resources are rolled back.
//! Successful mounts intentionally outlive the process so Bootengine can consume their paths.

use std::path::PathBuf;

use anyhow::{bail, Context, Error};
use log::{error, info};

use crate::{
    config::{ConfextMode, LoaderPaths},
    diagnostics,
    platform::{self, ImageMounter, System},
    recovery,
    slot::ActiveSlot,
};

mod manifest;
mod mounts;
mod publication;

use manifest::Manifest;
use mounts::MountSet;
use publication::{LinkSet, LowerdirOutput};

/// Native systemd activation link selected by the manifest.
#[derive(Debug)]
struct NativeLink {
    /// Runtime link path consumed by systemd.
    destination: PathBuf,
    /// Persistent image path visible after switching root.
    target: PathBuf,
}

/// Confext image prepared for the writable `/etc` overlay.
#[derive(Debug)]
struct OverlayImage {
    /// Manifest image name and release metadata suffix.
    name: String,
    /// Read-only DDI in the selected slot.
    source: PathBuf,
    /// Loader-owned mountpoint retained through root setup.
    mountpoint: PathBuf,
}

/// Complete mutation-free activation decision.
struct Plan {
    /// Native sysext and link-only confext entries.
    links: Vec<NativeLink>,
    /// Confext images that require custom mounting.
    mounts: Vec<OverlayImage>,
}

/// Manifest image kind and its storage/runtime directories.
#[derive(Clone, Copy)]
enum Kind {
    Sysext,
    Confext,
}

impl Kind {
    /// Returns the persistent slot subdirectory for this image kind.
    fn store_directory(self) -> &'static str {
        match self {
            Self::Sysext => "sysexts",
            Self::Confext => "confexts",
        }
    }

    /// Returns the systemd runtime directory for native activation.
    fn native_directory(self) -> &'static str {
        match self {
            Self::Sysext => "extensions",
            Self::Confext => "confexts",
        }
    }
}

impl Plan {
    /// Validates every selected image and maps it to one activation backend.
    fn build(
        paths: &LoaderPaths,
        slot: ActiveSlot,
        manifest: &Manifest,
        mode: ConfextMode,
    ) -> Result<Self, Error> {
        let mut plan = Self {
            links: Vec::new(),
            mounts: Vec::new(),
        };

        for (kind, entries) in [
            (Kind::Sysext, &manifest.sysexts),
            (Kind::Confext, &manifest.confexts),
        ] {
            for entry in entries {
                let filename = format!("{}.raw", entry.name);
                let relative = PathBuf::from(slot.name())
                    .join(kind.store_directory())
                    .join(&filename);

                let source = paths.store().join(&relative);
                platform::regular_file(&source).with_context(|| {
                    format!("selected image slot={slot} path={}", source.display())
                })?;

                if matches!(kind, Kind::Confext) && mode == ConfextMode::Overlay {
                    plan.mounts.push(OverlayImage {
                        name: entry.name.clone(),
                        source,
                        mountpoint: paths.mount_root().join(slot.name()).join(&entry.name),
                    });
                } else {
                    plan.links.push(NativeLink {
                        destination: paths.runtime().join(kind.native_directory()).join(filename),
                        target: paths.host_store().join(relative),
                    });
                }
            }
        }

        Ok(plan)
    }

    /// Returns whether activation has no links or mounts to publish.
    fn is_empty(&self) -> bool {
        self.links.is_empty() && self.mounts.is_empty()
    }
}

/// Prepares the selected slot for the remainder of initrd boot.
///
/// The slot directory and every selected image must already exist. On failure
/// before handoff, resources created by this invocation are rolled back. After
/// handoff commits, mounts and links remain live; marker cleanup failure is
/// returned without tearing them down. Production always uses [`System`];
/// dependency injection remains private to this module.
pub(super) fn run(paths: &LoaderPaths, slot: ActiveSlot, mode: ConfextMode) -> Result<(), Error> {
    run_inner(paths, slot, mode, &System)
}

/// Runs activation with an injected mount adapter for deterministic tests.
fn run_inner(
    paths: &LoaderPaths,
    slot: ActiveSlot,
    mode: ConfextMode,
    mounter: &impl ImageMounter,
) -> Result<(), Error> {
    let slot_dir = paths.slot_dir(slot);
    platform::directory(&slot_dir)?;

    let manifest = diagnostics::run_phase("manifest", || {
        Manifest::read(slot_dir.join("slot-loader.json"))
    })?;

    let plan = diagnostics::run_phase("selection", || Plan::build(paths, slot, &manifest, mode))?;

    info!(
        "event=plan_ready slot={slot} confext_mode={mode} symlink_count={} mount_count={}",
        plan.links.len(),
        plan.mounts.len()
    );

    activate(paths, plan, mounter)?;

    // Publication is already committed to /run. Marker failure still fails the unit, but must not
    // tear down published lowerdirs behind a consumer; root setup must require unit success.
    diagnostics::run_phase("pending_marker", || recovery::clear_pending(&slot_dir))?;
    info!("event=loader_ready slot={slot} native_merge=not_performed");
    Ok(())
}

/// Applies a fully validated plan and rolls back until the handoff is committed.
fn activate(paths: &LoaderPaths, plan: Plan, mounter: &impl ImageMounter) -> Result<(), Error> {
    if plan.is_empty() {
        info!("event=activation_skipped reason=empty_manifest");
    }

    let (links, output) = diagnostics::run_phase("preflight", || {
        Ok((
            LinkSet::preflight(plan.links)?,
            LowerdirOutput::preflight(paths.lowerdirs(), paths.mount_root())?,
        ))
    })?;

    let mut transaction = Transaction {
        links,
        mounts: MountSet::new(mounter),
        armed: true,
    };

    let result = (|| {
        let lowerdirs = diagnostics::run_phase("confext_mounts", || {
            transaction.mounts.prepare(&plan.mounts, paths.sysroot())
        })?;

        diagnostics::run_phase("native_links", || transaction.links.publish())?;

        diagnostics::run_phase("handoff", || output.publish(&lowerdirs))
    })();

    match result {
        Ok(()) => {
            transaction.armed = false;
            Ok(())
        }
        Err(error) => match transaction.rollback() {
            Ok(()) => Err(error),
            Err(cleanup) => {
                Err(error).with_context(|| format!("runtime rollback incomplete: {cleanup:#}"))
            }
        },
    }
}

/// Resources owned by one activation attempt before publication commits them.
struct Transaction<'a, M: ImageMounter> {
    /// Native links created or reused by this attempt.
    links: LinkSet,
    /// Confext mounts attempted by this invocation.
    mounts: MountSet<'a, M>,
    /// Whether dropping the transaction must still roll back.
    armed: bool,
}

impl<M: ImageMounter> Transaction<'_, M> {
    /// Removes owned links and mounts in reverse activation order.
    fn rollback(&mut self) -> Result<(), Error> {
        self.armed = false;

        diagnostics::run_phase("cleanup", || {
            let errors: Vec<_> = self
                .links
                .rollback()
                .into_iter()
                .chain(self.mounts.rollback())
                .collect();

            for error in &errors {
                error!("event=cleanup_failed error={error:#}");
            }

            if !errors.is_empty() {
                bail!(
                    "{}",
                    errors
                        .iter()
                        .map(|error| format!("{error:#}"))
                        .collect::<Vec<_>>()
                        .join("; ")
                );
            }

            Ok(())
        })
    }
}

impl<M: ImageMounter> Drop for Transaction<'_, M> {
    /// Rolls back an uncommitted transaction during unwinding or early return.
    fn drop(&mut self) {
        if self.armed {
            if let Err(error) = self.rollback() {
                error!("event=unwind_cleanup_failed error={error:#}");
            }
        }
    }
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

    use tempfile::TempDir;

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

    fn setup() -> (TempDir, LoaderPaths) {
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

        (temporary, paths)
    }

    fn manifest(paths: &LoaderPaths, slot: ActiveSlot, json: &str) {
        fs::write(
            paths.store().join(slot.name()).join("slot-loader.json"),
            json,
        )
        .unwrap();
    }

    fn image(paths: &LoaderPaths, slot: ActiveSlot, kind: &str, name: &str) -> PathBuf {
        let path = paths
            .store()
            .join(slot.name())
            .join(kind)
            .join(format!("{name}.raw"));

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
            let (_temporary, paths) = setup();
            image(&paths, slot, "sysexts", "runtime");
            image(&paths, slot, "sysexts", "unlisted");
            image(&paths, slot, "confexts", "defaults");
            fs::create_dir_all(paths.runtime().join("extensions")).unwrap();
            fs::write(paths.runtime().join("extensions/operator.raw"), "unrelated").unwrap();
            manifest(
                &paths,
                slot,
                r#"{"version":1,"sysexts":[{"name":"runtime"}],"confexts":[{"name":"defaults"}]}"#,
            );

            fs::create_dir_all(paths.lowerdirs().parent().unwrap()).unwrap();
            fs::write(
                paths.lowerdirs(),
                paths.mount_root().join("b/stale/etc").to_str().unwrap(),
            )
            .unwrap();

            run_inner(&paths, slot, ConfextMode::Systemd, &NoMounts).unwrap();
            run_inner(&paths, slot, ConfextMode::Systemd, &NoMounts).unwrap();
            for (native, kind, name) in [
                ("extensions", "sysexts", "runtime"),
                ("confexts", "confexts", "defaults"),
            ] {
                assert_eq!(
                    fs::read_link(paths.runtime().join(native).join(format!("{name}.raw")))
                        .unwrap(),
                    paths
                        .host_store()
                        .join(slot.name())
                        .join(kind)
                        .join(format!("{name}.raw"))
                );
            }

            assert!(fs::symlink_metadata(paths.runtime().join("extensions/unlisted.raw")).is_err());
            assert_eq!(
                fs::read_to_string(paths.runtime().join("extensions/operator.raw")).unwrap(),
                "unrelated"
            );

            assert!(!paths.lowerdirs().exists());
        }
    }

    #[test]
    fn bad_inputs_and_output_conflicts_fail_before_mounting_or_publishing() {
        for failure in ["missing", "symlink", "collision", "output"] {
            let (_temporary, paths) = setup();
            let mounter = MockMounter::new();
            manifest(
                &paths,
                ActiveSlot::A,
                r#"{"version":1,"sysexts":[{"name":"runtime"}],"confexts":[{"name":"defaults"}]}"#,
            );

            image(&paths, ActiveSlot::A, "sysexts", "runtime");
            match failure {
                "missing" => {}
                "symlink" => unix_fs::symlink(
                    "../sysexts/runtime.raw",
                    paths.store().join("a/confexts/defaults.raw"),
                )
                .unwrap(),
                _ => {
                    image(&paths, ActiveSlot::A, "confexts", "defaults");
                    if failure == "collision" {
                        fs::create_dir_all(paths.runtime().join("extensions")).unwrap();
                        fs::write(paths.runtime().join("extensions/runtime.raw"), "unrelated")
                            .unwrap();
                    } else {
                        fs::create_dir_all(paths.lowerdirs()).unwrap();
                    }
                }
            }

            run_inner(&paths, ActiveSlot::A, ConfextMode::Overlay, &mounter).unwrap_err();
            assert!(mounter.mounted.borrow().is_empty());
        }
    }

    #[test]
    fn overlay_publishes_manifest_order_after_validation() {
        let (_temporary, paths) = setup();
        let mounter = MockMounter::new();
        image(&paths, ActiveSlot::A, "confexts", "z-high");
        image(&paths, ActiveSlot::A, "confexts", "a-low");
        manifest(
            &paths,
            ActiveSlot::A,
            r#"{"version":1,"confexts":[{"name":"z-high"},{"name":"a-low"}]}"#,
        );

        run_inner(&paths, ActiveSlot::A, ConfextMode::Overlay, &mounter).unwrap();
        let prefix = paths.mount_root().join("a");
        assert_eq!(
            fs::read_to_string(paths.lowerdirs()).unwrap(),
            format!(
                "{}:{}",
                prefix.join("z-high/etc").display(),
                prefix.join("a-low/etc").display()
            )
        );

        assert!(!paths.runtime().join("confexts").exists());
        assert_eq!(mounter.mounted.borrow().len(), 2);
        assert!(mounter.unmounted.borrow().is_empty());
        for mount in mounter.mounted.borrow().iter() {
            assert!(mount.exists());
        }
    }

    #[test]
    fn failed_mount_validation_or_output_rolls_back_but_preserves_the_pending_marker() {
        for failure in ["mount", "compatibility", "publication"] {
            let (_temporary, paths) = setup();
            let mut mounter = MockMounter::new();
            image(&paths, ActiveSlot::A, "sysexts", "runtime");
            image(&paths, ActiveSlot::A, "confexts", "first");
            let last = image(&paths, ActiveSlot::A, "confexts", "last");
            manifest(
                &paths,
                ActiveSlot::A,
                r#"{"version":1,"sysexts":[{"name":"runtime"}],"confexts":[{"name":"first"},{"name":"last"}]}"#,
            );

            let pending = paths.store().join("a/slot-loader.pending");
            fs::write(&pending, "").unwrap();
            match failure {
                "mount" => mounter.fail_mount = Some("last"),
                "compatibility" => fs::write(last, "ID=wrong\nCONFEXT_ID=defaults").unwrap(),
                _ => mounter.fail_output = Some(paths.lowerdirs()),
            }

            run_inner(&paths, ActiveSlot::A, ConfextMode::Overlay, &mounter).unwrap_err();
            assert!(fs::symlink_metadata(paths.runtime().join("extensions/runtime.raw")).is_err());
            assert!(!paths.lowerdirs().is_file());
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
        let (_temporary, paths) = setup();
        let mut mounter = MockMounter::new();
        image(&paths, ActiveSlot::A, "confexts", "first");
        image(&paths, ActiveSlot::A, "confexts", "last");
        manifest(
            &paths,
            ActiveSlot::A,
            r#"{"version":1,"confexts":[{"name":"first"},{"name":"last"}]}"#,
        );

        mounter.fail_mount = Some("last");
        mounter.fail_unmount = true;
        let error = run_inner(&paths, ActiveSlot::A, ConfextMode::Overlay, &mounter).unwrap_err();
        let chain = format!("{error:#}");
        assert!(
            chain.contains("injected mount error") && chain.contains("injected unmount error"),
            "{chain}"
        );

        assert_eq!(mounter.unmounted.borrow().len(), 2);
        assert!(!paths.lowerdirs().exists());
    }

    #[test]
    fn unwinding_also_cleans_attempted_mounts_without_publishing_a_handoff() {
        let (_temporary, paths) = setup();
        let mut mounter = MockMounter::new();
        image(&paths, ActiveSlot::A, "confexts", "first");
        image(&paths, ActiveSlot::A, "confexts", "last");
        manifest(
            &paths,
            ActiveSlot::A,
            r#"{"version":1,"confexts":[{"name":"first"},{"name":"last"}]}"#,
        );

        mounter.panic_mount = Some("last");
        let result = panic::catch_unwind(AssertUnwindSafe(|| {
            run_inner(&paths, ActiveSlot::A, ConfextMode::Overlay, &mounter).unwrap();
        }));

        assert!(result.is_err());
        assert_eq!(mounter.unmounted.borrow().len(), 2);
        assert!(!paths.lowerdirs().exists());
        for mount in mounter.mounted.borrow().iter() {
            assert!(!mount.exists());
        }
    }

    #[test]
    fn empty_manifest_is_a_runtime_noop_but_clears_its_pending_marker() {
        let (_temporary, paths) = setup();
        let mounter = MockMounter::new();
        manifest(&paths, ActiveSlot::A, r#"{"version":1}"#);
        let pending = paths.store().join("a/slot-loader.pending");
        fs::write(&pending, "").unwrap();
        run_inner(&paths, ActiveSlot::A, ConfextMode::Overlay, &mounter).unwrap();
        assert!(!paths.runtime().exists());
        assert!(!pending.exists());
    }

    #[test]
    fn link_only_empty_manifest_removes_an_owned_stale_handoff() {
        let (_temporary, paths) = setup();
        let mounter = MockMounter::new();
        manifest(&paths, ActiveSlot::A, r#"{"version":1}"#);
        fs::create_dir_all(paths.lowerdirs().parent().unwrap()).unwrap();
        fs::write(
            paths.lowerdirs(),
            paths.mount_root().join("b/old/etc").to_str().unwrap(),
        )
        .unwrap();

        run_inner(&paths, ActiveSlot::A, ConfextMode::Systemd, &mounter).unwrap();
        assert!(!paths.lowerdirs().exists());
        assert!(mounter.mounted.borrow().is_empty());
    }

    #[test]
    fn marker_cleanup_failure_does_not_tear_down_committed_resources() {
        let (_temporary, paths) = setup();
        let mounter = MockMounter::new();
        image(&paths, ActiveSlot::A, "sysexts", "runtime");
        manifest(
            &paths,
            ActiveSlot::A,
            r#"{"version":1,"sysexts":[{"name":"runtime"}]}"#,
        );

        unix_fs::symlink(
            "slot-loader.json",
            paths.store().join("a/slot-loader.pending"),
        )
        .unwrap();

        run_inner(&paths, ActiveSlot::A, ConfextMode::Overlay, &mounter).unwrap_err();
        assert!(fs::read_link(paths.runtime().join("extensions/runtime.raw")).is_ok());
        assert!(mounter.unmounted.borrow().is_empty());
    }
}
