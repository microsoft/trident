//! Runtime publication: native links and the atomic Bootengine handoff.

use std::{
    ffi::OsStr,
    fs,
    io::{self, Write},
    os::unix::fs as unix_fs,
    path::{Component, Path, PathBuf},
};

use anyhow::{anyhow, ensure, Context, Error};
use log::{debug, info};
use tempfile::NamedTempFile;

use crate::platform;

use super::plan::NativeLink;

const ETC_DIRECTORY: &str = "etc";
const MAX_HANDOFF_BYTES: u64 = 16 * 1024 * 1024;

/// Tracks only links created by this invocation; matching pre-existing links are never rolled back.
pub(super) struct LinkSet {
    /// Complete set of selected native links.
    links: Vec<NativeLink>,
    /// Indices of links created by this invocation.
    created: Vec<usize>,
}

impl LinkSet {
    /// Rejects link conflicts before any runtime mutation.
    ///
    /// Missing destinations and exact pre-existing links are accepted.
    /// Unrelated files, directories, or links to another target fail.
    pub(super) fn preflight(links: Vec<NativeLink>) -> Result<Self, Error> {
        for link in &links {
            inspect_link(link)?;
        }

        Ok(Self {
            links,
            created: Vec::new(),
        })
    }

    /// Reuses exact links and creates missing links in plan order.
    ///
    /// Only newly created links become rollback-owned. If publication fails,
    /// callers must invoke [`LinkSet::rollback`] before releasing the plan.
    pub(super) fn publish(&mut self) -> Result<(), Error> {
        for (index, link) in self.links.iter().enumerate() {
            if inspect_link(link)? {
                debug!(
                    "event=link_reused destination={} target={}",
                    link.destination.display(),
                    link.target.display()
                );

                continue;
            }

            platform::create_directory(link.destination.parent().context("link has no parent")?)?;
            unix_fs::symlink(&link.target, &link.destination).with_context(|| {
                format!(
                    "linking {} -> {}",
                    link.destination.display(),
                    link.target.display()
                )
            })?;

            self.created.push(index);
            debug!(
                "event=link_created destination={} target={}",
                link.destination.display(),
                link.target.display()
            );
        }

        info!(
            "event=links_ready selected={} created={}",
            self.links.len(),
            self.created.len()
        );

        Ok(())
    }

    /// Removes only links created by this invocation and left unchanged.
    ///
    /// Exact pre-existing links are never removed. Cleanup continues after
    /// conflicts or I/O errors and returns every failure.
    pub(super) fn rollback(&mut self) -> Vec<Error> {
        let mut errors = Vec::new();
        while let Some(index) = self.created.pop() {
            let link = &self.links[index];
            let result: Result<(), Error> = (|| {
                if inspect_link(link)? {
                    fs::remove_file(&link.destination).with_context(|| {
                        format!("removing created link {}", link.destination.display())
                    })?;

                    debug!(
                        "event=link_removed destination={}",
                        link.destination.display()
                    );
                }

                Ok(())
            })();

            if let Err(error) = result {
                errors.push(error);
            }
        }

        errors
    }
}

/// Returns true only for the exact expected symlink, including dangling post-switch-root targets.
fn inspect_link(link: &NativeLink) -> Result<bool, Error> {
    platform::directory_exists(link.destination.parent().context("link has no parent")?)?;
    match fs::symlink_metadata(&link.destination) {
        Ok(metadata) => {
            ensure!(
                metadata.is_symlink() && fs::read_link(&link.destination)? == link.target,
                "conflicting activation path {}",
                link.destination.display()
            );

            Ok(true)
        }
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(false),
        Err(error) => {
            Err(error).with_context(|| format!("inspecting {}", link.destination.display()))
        }
    }
}

/// Atomic Bootengine handoff and its ownership boundary.
#[derive(Debug)]
pub(super) struct LowerdirOutput {
    /// Published colon-separated lowerdir list.
    path: PathBuf,
    /// Prefix proving that an existing handoff belongs to this loader.
    mount_root: PathBuf,
}

impl LowerdirOutput {
    /// Validates existing state before activation mutates runtime state.
    ///
    /// Existing output must be a regular file containing only paths beneath
    /// `mount_root`. Validation does not require the referenced mounts to exist.
    pub(super) fn preflight(path: PathBuf, mount_root: PathBuf) -> Result<Self, Error> {
        let output = Self { path, mount_root };
        output.check()?;
        Ok(output)
    }

    /// Accepts only absent or syntactically loader-owned existing output.
    fn check(&self) -> Result<(), Error> {
        platform::directory_exists(self.path.parent().context("output has no parent")?)?;

        match fs::symlink_metadata(&self.path) {
            Ok(metadata) => {
                ensure!(
                    metadata.is_file(),
                    "non-regular lowerdir output {}",
                    self.path.display()
                );

                let existing = platform::read_bounded(&self.path, MAX_HANDOFF_BYTES)?;
                decode(&existing, &self.mount_root).with_context(|| {
                    format!("refusing unowned lowerdir output {}", self.path.display())
                })?;
            }
            Err(error) if error.kind() == io::ErrorKind::NotFound => {}
            Err(error) => return Err(error).context("inspecting lowerdir output"),
        }

        Ok(())
    }

    /// Publishes the complete Bootengine handoff.
    ///
    /// Non-empty output is replaced with one atomic rename. Empty output removes
    /// only a validated loader-owned stale file. `/run` is ephemeral, so no
    /// persistent-storage directory sync is required.
    pub(super) fn publish(&self, lowerdirs: &[PathBuf]) -> Result<(), Error> {
        let value = encode(lowerdirs, &self.mount_root)?;
        self.check()?;

        if lowerdirs.is_empty() {
            let removed = platform::remove_regular(&self.path)?;
            info!(
                "event=lowerdirs_absent path={} stale_removed={removed}",
                self.path.display()
            );

            return Ok(());
        }

        let parent = self.path.parent().context("output has no parent")?;
        platform::create_directory(parent)?;
        let mut temporary = NamedTempFile::new_in(parent)?;
        temporary
            .write_all(value.as_bytes())
            .context("writing lowerdir handoff")?;

        temporary
            .persist(&self.path)
            .with_context(|| format!("publishing {}", self.path.display()))?;

        info!(
            "event=lowerdirs_published path={} count={}",
            self.path.display(),
            lowerdirs.len()
        );

        Ok(())
    }
}

/// Encodes validated lowerdirs without exceeding the bounded handoff size.
fn encode(lowerdirs: &[PathBuf], mount_root: &Path) -> Result<String, Error> {
    let value = lowerdirs
        .iter()
        .map(|path| validate_lowerdir(path, mount_root))
        .collect::<Result<Vec<_>, _>>()?
        .join(":");

    ensure!(
        value.len() as u64 <= MAX_HANDOFF_BYTES,
        "lowerdir handoff exceeds {MAX_HANDOFF_BYTES} bytes"
    );

    Ok(value)
}

/// Validates an existing handoff without requiring its mounts to remain present.
fn decode(value: &str, mount_root: &Path) -> Result<(), Error> {
    ensure!(!value.is_empty(), "empty handoff files are not owned");

    for path in value.split(':') {
        validate_lowerdir(Path::new(path), mount_root)?;
    }

    Ok(())
}

/// Requires exactly `<mount-root>/<slot>/<image>/etc`.
fn validate_lowerdir<'a>(path: &'a Path, mount_root: &Path) -> Result<&'a str, Error> {
    let value = path.to_str().context("non-UTF8 overlay lowerdir")?;

    ensure!(
        path.is_absolute()
            && !value
                .chars()
                .any(|character| character.is_control() || matches!(character, ':' | ',' | '\\')),
        "unsafe overlay lowerdir {}",
        path.display()
    );

    let mut components = path
        .strip_prefix(mount_root)
        .context("lowerdir is outside the loader mount root")?
        .components();

    let slot = match components.next() {
        Some(Component::Normal(slot)) => slot,
        _ => return Err(anyhow!("lowerdir has no slot component")),
    };

    ensure!(
        matches!(slot.to_str(), Some("a" | "b")),
        "invalid lowerdir slot {slot:?}"
    );

    ensure!(
        matches!(components.next(), Some(Component::Normal(_))),
        "lowerdir has no image component"
    );

    ensure!(
        matches!(components.next(), Some(Component::Normal(name)) if name == OsStr::new(ETC_DIRECTORY))
            && components.next().is_none(),
        "lowerdir does not end at an image /etc directory"
    );

    Ok(value)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn link(root: &Path, name: &str) -> NativeLink {
        NativeLink {
            destination: root.join(format!("{name}.raw")),
            target: format!("/var/lib/aclslot/a/sysexts/{name}.raw").into(),
        }
    }

    #[test]
    fn rollback_removes_only_new_links_and_preserves_a_replaced_destination() {
        let root = tempfile::tempdir().unwrap();
        let existing = link(root.path(), "existing");
        unix_fs::symlink(&existing.target, &existing.destination).unwrap();
        let mut links = LinkSet::preflight(vec![
            existing,
            link(root.path(), "new"),
            link(root.path(), "replaced"),
        ])
        .unwrap();

        links.publish().unwrap();
        fs::remove_file(root.path().join("replaced.raw")).unwrap();
        fs::write(root.path().join("replaced.raw"), "other writer").unwrap();
        let errors = links.rollback();
        assert_eq!(errors.len(), 1);
        assert!(fs::read_link(root.path().join("existing.raw")).is_ok());
        assert!(fs::symlink_metadata(root.path().join("new.raw")).is_err());
        assert_eq!(
            fs::read_to_string(root.path().join("replaced.raw")).unwrap(),
            "other writer"
        );
    }

    #[test]
    fn bad_lowerdirs_preserve_previous_publication_and_create_no_temporary_files() {
        let root = tempfile::tempdir().unwrap();
        let mount_root = root.path().join("mounts");
        let path = root.path().join("lowerdirs");
        let previous = mount_root.join("a/previous/etc");
        fs::write(&path, previous.to_str().unwrap()).unwrap();
        let output = LowerdirOutput::preflight(path.clone(), mount_root.clone()).unwrap();
        for value in [
            "relative",
            "/run/a:b",
            "/run/a,b",
            "/run/a\\b",
            "/run/a\nb",
            "/run/operator/etc",
        ] {
            output.publish(&[value.into()]).unwrap_err();
            assert_eq!(
                fs::read_to_string(&path).unwrap(),
                previous.to_str().unwrap()
            );
        }

        assert_eq!(fs::read_dir(root.path()).unwrap().count(), 1);
        let high = mount_root.join("a/high/etc");
        let low = mount_root.join("a/low/etc");
        output.publish(&[high.clone(), low.clone()]).unwrap();
        assert_eq!(
            fs::read_to_string(&path).unwrap(),
            format!("{}:{}", high.display(), low.display())
        );
    }

    #[test]
    fn conflicting_outputs_are_preserved() {
        let root = tempfile::tempdir().unwrap();
        let path = root.path().join("lowerdirs");
        let victim = root.path().join("victim");
        fs::write(&victim, "keep").unwrap();
        unix_fs::symlink(&victim, &path).unwrap();
        LowerdirOutput::preflight(path.clone(), root.path().join("mounts")).unwrap_err();
        assert_eq!(fs::read_to_string(&victim).unwrap(), "keep");
        fs::remove_file(&path).unwrap();
        fs::write(&path, "/run/operator/etc").unwrap();
        LowerdirOutput::preflight(path.clone(), root.path().join("mounts")).unwrap_err();
        assert_eq!(fs::read_to_string(path).unwrap(), "/run/operator/etc");
    }
}
