//! Activation decision and transactional execution.

use std::path::PathBuf;

use anyhow::{bail, Context, Error};
use log::{error, info};

use crate::{
    context::{ConfextMode, LoaderContext},
    diagnostics,
    platform::{self, ImageMounter},
};

use super::{
    manifest::Manifest,
    mounts::MountSet,
    publication::{LinkSet, LowerdirOutput},
};

/// Native systemd activation link selected by the manifest.
#[derive(Debug)]
pub(super) struct NativeLink {
    /// Runtime link path consumed by systemd.
    pub(super) destination: PathBuf,
    /// Persistent image path visible after switching root.
    pub(super) target: PathBuf,
}

/// Confext image prepared for the writable `/etc` overlay.
#[derive(Debug)]
pub(super) struct OverlayImage {
    /// Manifest image name and release metadata suffix.
    pub(super) name: String,
    /// Read-only DDI in the selected slot.
    pub(super) source: PathBuf,
    /// Loader-owned mountpoint retained through root setup.
    pub(super) mountpoint: PathBuf,
}

/// Complete activation decision bound to its boot context.
pub(super) struct Plan<'a> {
    /// Boot context that every planned effect was derived from.
    context: &'a LoaderContext,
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

impl<'a> Plan<'a> {
    /// Validates selected images and maps each one to exactly one backend.
    ///
    /// Every manifest entry must resolve to a regular file beneath the active
    /// slot. This function performs no runtime mutation and preserves manifest
    /// order for confext overlay precedence.
    pub(super) fn build(
        context: &'a LoaderContext,
        manifest: &Manifest,
        mode: ConfextMode,
    ) -> Result<Self, Error> {
        let slot = context.active_slot_name();
        let mut plan = Self {
            context,
            links: Vec::new(),
            mounts: Vec::new(),
        };

        for (kind, entries) in [
            (Kind::Sysext, &manifest.sysexts),
            (Kind::Confext, &manifest.confexts),
        ] {
            for entry in entries {
                let filename = format!("{}.raw", entry.name);
                let relative = PathBuf::from(slot)
                    .join(kind.store_directory())
                    .join(&filename);

                let source = context.store().join(&relative);
                platform::regular_file(&source).with_context(|| {
                    format!("selected image slot={slot} path={}", source.display())
                })?;

                if matches!(kind, Kind::Confext) && mode == ConfextMode::Overlay {
                    plan.mounts.push(OverlayImage {
                        name: entry.name.clone(),
                        source,
                        mountpoint: context.mount_root().join(slot).join(&entry.name),
                    });
                } else {
                    plan.links.push(NativeLink {
                        destination: context
                            .runtime()
                            .join(kind.native_directory())
                            .join(filename),
                        target: context.host_store().join(relative),
                    });
                }
            }
        }

        Ok(plan)
    }

    /// Returns the number of native activation links.
    ///
    /// This count includes exact pre-existing links that publication may reuse.
    pub(super) fn link_count(&self) -> usize {
        self.links.len()
    }

    /// Returns the number of confext images requiring custom mounts.
    ///
    /// Link-only confexts are counted by [`Plan::link_count`] instead.
    pub(super) fn mount_count(&self) -> usize {
        self.mounts.len()
    }

    /// Applies this plan and commits the runtime handoff.
    ///
    /// Effects are ordered as mounts, native links, then atomic handoff.
    /// Failures before commit roll back resources owned by this invocation;
    /// successful mounts intentionally remain visible to Bootengine.
    pub(super) fn activate(self, mounter: &impl ImageMounter) -> Result<(), Error> {
        if self.is_empty() {
            info!("event=activation_skipped reason=empty_manifest");
        }

        let Self {
            context,
            links,
            mounts,
        } = self;

        let (links, output) = diagnostics::run_phase("preflight", || {
            Ok((
                LinkSet::preflight(links)?,
                LowerdirOutput::preflight(context.lowerdirs(), context.mount_root())?,
            ))
        })?;

        let mut transaction = Transaction {
            links,
            mounts: MountSet::new(mounter),
            armed: true,
        };

        let result = (|| {
            let lowerdirs = diagnostics::run_phase("confext_mounts", || {
                transaction.mounts.prepare(&mounts, context.sysroot())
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

    /// Returns whether activation has no links or mounts to publish.
    fn is_empty(&self) -> bool {
        self.links.is_empty() && self.mounts.is_empty()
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
