use std::{cmp::Ordering, fmt::Display, iter, path::PathBuf};

use anyhow::{ensure, Error};
use log::trace;
use serde::{Deserialize, Deserializer};
use strum_macros::Display;
use uuid::Uuid;

use osutils::osrelease::OsRelease;
use sysdefs::{
    arch::{PackageArchitecture, SystemArchitecture},
    osuuid::OsUuid,
    partition_types::DiscoverablePartitionType,
};
use trident_api::primitives::hash::Sha384Hash;

use crate::osimage::{
    bootloader::{
        Bootloader as OsImageBootloader, BootloaderType as OsImageBootloaderType,
        SystemdBoot as OsImageSystemdBoot, SystemdBootEntry as OsImageSystemdBootEntry,
        SystemdBootEntryType as OsImageSystemdBootEntryType,
    },
    OsImageFileSystemType,
};

/// Enum of known COSI metadata versions up to the current implementation.
#[derive(Debug, Eq, PartialEq)]
pub(super) enum KnownMetadataVersion {
    /// Base version of the COSI metadata specification.
    #[allow(dead_code)]
    V1_0,

    /// COSI metadata specification version 1.1.
    ///
    /// Introduces bootloader metadata.
    V1_1,

    /// COSI metadata specification version 1.2.
    ///
    /// Introduces partition metadata.
    V1_2,

    /// COSI metadata specification version 1.3.
    ///
    /// Introduces the efitreeloader/MSHV/systemd-boot bootloader type and
    /// bundled extension metadata.
    #[allow(dead_code)]
    V1_3,

    /// COSI metadata specification version 1.4.
    ///
    /// Introduces producer-declared extension activation policy.
    V1_4,
}

pub(super) const LATEST_RECOGNIZED_METADATA_VERSION: KnownMetadataVersion =
    KnownMetadataVersion::V1_4;

impl KnownMetadataVersion {
    pub(super) fn as_version(&self) -> MetadataVersion {
        match self {
            Self::V1_0 => MetadataVersion { major: 1, minor: 0 },
            Self::V1_1 => MetadataVersion { major: 1, minor: 1 },
            Self::V1_2 => MetadataVersion { major: 1, minor: 2 },
            Self::V1_3 => MetadataVersion { major: 1, minor: 3 },
            Self::V1_4 => MetadataVersion { major: 1, minor: 4 },
        }
    }
}

impl Display for KnownMetadataVersion {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        self.as_version().fmt(f)
    }
}

/// COSI metadata version reader.
///
/// This struct only attempts to parse the COSI metadata version to ensure that
/// the version is supported by the current implementation.
#[derive(Debug, Deserialize, Clone)]
#[serde(rename_all = "camelCase")]
pub(super) struct CosiMetadataVersion {
    /// The spec version of this COSI file.
    pub version: MetadataVersion,
}

/// COSI metadata as defined by the COSI specification.
///
/// [COSI Specification](/dev-docs/specs/Composable-OS-Image.md)

#[derive(Debug, Deserialize, Clone, Eq, PartialEq)]
#[serde(rename_all = "camelCase")]
pub(crate) struct CosiMetadata {
    /// The spec version of this COSI file.
    pub version: MetadataVersion,

    /// The architecture of the OS.
    pub os_arch: SystemArchitecture,

    /// The release of the OS.
    #[allow(dead_code)]
    pub os_release: OsRelease,

    /// The images that make up the OS.
    pub images: Vec<Image>,

    /// The list of OS packages that are part of the OS.
    ///
    /// The option is important to know if the list is present and empty or not
    /// present at all.
    #[allow(dead_code)]
    #[serde(default)]
    pub os_packages: Option<Vec<OsPackage>>,

    /// The unique ID of this COSI file.
    #[allow(dead_code)]
    #[serde(default)]
    pub id: Option<Uuid>,

    /// The bootloader of this COSI file.
    #[allow(dead_code)]
    #[serde(default)]
    pub bootloader: Option<Bootloader>,

    /// Original disk metadata.
    #[serde(default)]
    pub disk: Option<DiskInfo>,

    /// Compression information.
    #[serde(default)]
    pub compression: Option<CompressionInfo>,

    /// Bundled system and configuration extension metadata.
    ///
    /// Parsing this field does not register or consume extension payloads.
    #[allow(dead_code)]
    #[serde(default)]
    pub(super) extensions: Option<Extensions>,
}

#[cfg(test)]
impl Default for CosiMetadata {
    /// Supplies neutral values for fields that individual test fixtures do not exercise.
    fn default() -> Self {
        Self {
            version: KnownMetadataVersion::V1_0.as_version(),
            os_arch: SystemArchitecture::Amd64,
            os_release: OsRelease::default(),
            images: Vec::new(),
            os_packages: None,
            id: None,
            bootloader: None,
            disk: None,
            compression: None,
            extensions: None,
        }
    }
}

impl CosiMetadata {
    // Returns whether the COSI metadata describes a standalone-UKI-based
    // bootloader. In this version of Trident, only the FIRST entry is
    // considered.
    pub(crate) fn is_uki(&self) -> bool {
        let Some(bootloader) = &self.bootloader else {
            return false;
        };

        let Some(sdb) = &bootloader.systemd_boot else {
            return false;
        };

        let Some(first_entry) = sdb.entries.first() else {
            return false;
        };

        first_entry.boot_type == SystemdBootloaderType::UkiStandalone
    }

    pub(crate) fn bootloader(&self) -> Option<OsImageBootloader> {
        self.bootloader.as_ref().map(OsImageBootloader::from)
    }

    /// Returns the ESP filesystem image.
    pub(super) fn get_esp_filesystem(&self) -> Result<&Image, Error> {
        let matches = self
            .images
            .iter()
            .filter(|image| image.is_esp())
            .collect::<Vec<_>>();

        ensure!(
            matches.len() == 1,
            "Expected exactly one ESP filesystem image, found {}",
            matches.len()
        );

        let esp_image = matches[0];

        trace!(
            "Found ESP filesystem image at '{}': {:#?}",
            esp_image.mount_point.display(),
            esp_image
        );

        Ok(esp_image)
    }

    /// Returns an iterator over all images that are NOT the ESP filesystem image.
    pub(super) fn get_regular_filesystems(&self) -> impl Iterator<Item = &Image> {
        self.images.iter().filter(|image| !image.is_esp())
    }

    /// Returns an iterator over all *filesystem* image files in the COSI
    /// metadata, including verity files if present.
    pub(super) fn filesystem_image_files(&self) -> impl Iterator<Item = &ImageFile> {
        self.images
            // Iterate over all images
            .iter()
            // Get a flattened iterator over the image files and their verity files
            // (if any)
            .flat_map(|fs| {
                iter::once(&fs.file).chain(fs.verity.as_ref().map(|verity| &verity.file))
            })
    }

    /// Returns every bundled extension with its declared kind.
    pub(super) fn extension_images(
        &self,
    ) -> impl Iterator<Item = (ExtensionKind, &ExtensionImage)> {
        self.extensions.iter().flat_map(|extensions| {
            extensions
                .sysexts
                .iter()
                .map(|extension| (ExtensionKind::Sysext, extension))
                .chain(
                    extensions
                        .confexts
                        .iter()
                        .map(|extension| (ExtensionKind::Confext, extension)),
                )
        })
    }
}

#[derive(Debug, Clone, Copy, Eq, PartialEq)]
pub(crate) struct MetadataVersion {
    pub major: u32,
    pub minor: u32,
}

impl PartialOrd for MetadataVersion {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl Ord for MetadataVersion {
    fn cmp(&self, other: &Self) -> Ordering {
        match self.major.cmp(&other.major) {
            Ordering::Equal => self.minor.cmp(&other.minor),
            ord => ord,
        }
    }
}

impl Display for MetadataVersion {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}.{}", self.major, self.minor)
    }
}

impl PartialEq<MetadataVersion> for KnownMetadataVersion {
    fn eq(&self, other: &MetadataVersion) -> bool {
        self.as_version() == *other
    }
}

impl PartialOrd<MetadataVersion> for KnownMetadataVersion {
    fn partial_cmp(&self, other: &MetadataVersion) -> Option<Ordering> {
        Some(self.as_version().cmp(other))
    }
}

impl PartialEq<KnownMetadataVersion> for MetadataVersion {
    fn eq(&self, other: &KnownMetadataVersion) -> bool {
        *self == other.as_version()
    }
}

impl PartialOrd<KnownMetadataVersion> for MetadataVersion {
    fn partial_cmp(&self, other: &KnownMetadataVersion) -> Option<Ordering> {
        Some(self.cmp(&other.as_version()))
    }
}

#[derive(Debug, Deserialize, Clone, Eq, PartialEq)]
#[serde(rename_all = "camelCase")]
pub(crate) struct Image {
    #[serde(rename = "image")]
    pub file: ImageFile,

    pub mount_point: PathBuf,

    #[serde(deserialize_with = "display_fs_type_field_name")]
    pub fs_type: OsImageFileSystemType,

    pub fs_uuid: OsUuid,

    pub part_type: DiscoverablePartitionType,

    pub verity: Option<VerityMetadata>,
}

impl Image {
    pub fn is_esp(&self) -> bool {
        self.part_type == DiscoverablePartitionType::Esp
    }
}

#[derive(Debug, Deserialize, Clone, Eq, PartialEq)]
#[serde(rename_all = "camelCase")]
pub(crate) struct ImageFile {
    pub path: PathBuf,

    pub compressed_size: u64,

    pub uncompressed_size: u64,

    pub sha384: Sha384Hash,
}

/// Bundled extension images grouped by activation kind.
#[allow(dead_code)]
#[derive(Debug, Deserialize, Clone, Eq, PartialEq)]
#[serde(rename_all = "camelCase")]
pub(super) struct Extensions {
    /// System extension images.
    #[serde(default)]
    pub(super) sysexts: Vec<ExtensionImage>,

    /// Configuration extension images.
    #[serde(default)]
    pub(super) confexts: Vec<ExtensionImage>,
}

/// Extension kind declared by the containing metadata array.
#[derive(Debug, Clone, Copy, Eq, Hash, PartialEq)]
pub(super) enum ExtensionKind {
    /// System extension image.
    Sysext,

    /// Configuration extension image.
    Confext,
}

impl ExtensionKind {
    /// Returns the stable metadata kind name.
    pub(super) fn name(self) -> &'static str {
        match self {
            Self::Sysext => "sysext",
            Self::Confext => "confext",
        }
    }
}

/// Producer-declared desired activation policy for one extension.
#[derive(Debug, Deserialize, Clone, Copy, Default, Eq, PartialEq)]
#[serde(rename_all = "kebab-case")]
pub(super) enum ExtensionActivation {
    /// Permit the normal boot activation path to select the image.
    #[default]
    Automatic,

    /// Retain the image without automatic boot activation.
    Explicit,
}

/// One bundled extension DDI described by COSI metadata.
#[allow(dead_code)]
#[derive(Debug, Deserialize, Clone, Eq, PartialEq)]
#[serde(rename_all = "camelCase")]
pub(super) struct ExtensionImage {
    /// Extension identity matching the DDI release metadata.
    pub(super) id: String,

    /// Compressed image member and delivery hash.
    pub(super) image: ImageFile,

    /// Content hash of the complete uncompressed DDI.
    pub(super) uncompressed_sha384: Sha384Hash,

    /// Optional requested destination for the uncompressed DDI.
    #[serde(default)]
    pub(super) path: Option<PathBuf>,

    /// Desired activation policy, defaulting to normal boot activation.
    #[serde(default)]
    pub(super) activation: ExtensionActivation,
}

#[derive(Debug, Deserialize, Clone, Eq, PartialEq)]
#[serde(rename_all = "camelCase")]
pub(crate) struct VerityMetadata {
    #[serde(rename = "image")]
    pub file: ImageFile,

    pub roothash: String,
}

#[derive(Debug, Deserialize, Clone, Eq, PartialEq)]
#[serde(rename_all = "camelCase")]
pub(crate) struct OsPackage {
    #[allow(dead_code)]
    pub name: String,

    #[allow(dead_code)]
    pub version: String,

    #[allow(dead_code)]
    #[serde(default)]
    pub release: Option<String>,

    #[allow(dead_code)]
    #[serde(default)]
    pub arch: Option<PackageArchitecture>,
}

impl<'de> Deserialize<'de> for MetadataVersion {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: Deserializer<'de>,
    {
        let ver_str = String::deserialize(deserializer)?;
        let (major, minor) = ver_str.split_once('.').ok_or_else(|| {
            serde::de::Error::custom("version string must be in the format of 'major.minor'")
        })?;
        let major = major
            .parse::<u32>()
            .map_err(|_| serde::de::Error::custom("major version must be a valid u32"))?;
        let minor = minor
            .parse::<u32>()
            .map_err(|_| serde::de::Error::custom("minor version must be a valid u32"))?;
        Ok(MetadataVersion { major, minor })
    }
}

/// Displays a custom error message when deserializing `fs_type` field in an OS image, indicating
/// the name of the field that resulted in the deserialization error.
fn display_fs_type_field_name<'de, D>(deserializer: D) -> Result<OsImageFileSystemType, D::Error>
where
    D: serde::Deserializer<'de>,
{
    OsImageFileSystemType::deserialize(deserializer)
        .map_err(|err| serde::de::Error::custom(format!("Unknown filesystem type: {err}")))
}

#[derive(Debug, Deserialize, Clone, Eq, PartialEq)]
#[serde(rename_all = "camelCase")]
pub(crate) struct Bootloader {
    #[allow(dead_code)]
    #[serde(rename = "type")]
    pub bootloader_type: BootloaderType,

    #[allow(dead_code)]
    pub systemd_boot: Option<SystemdBoot>,
}

#[derive(Debug, Deserialize, Clone, Eq, PartialEq)]
pub(crate) enum BootloaderType {
    #[serde(rename = "systemd-boot")]
    SystemdBoot,

    #[serde(rename = "grub")]
    Grub,

    #[serde(rename = "efitreeloader-mshv-systemd-boot")]
    EfitreeloaderMshvSystemdBoot,

    #[serde(untagged)]
    Unknown(String),
}

#[derive(Debug, Deserialize, Clone, Eq, PartialEq)]
#[serde(rename_all = "camelCase")]
pub(crate) struct SystemdBoot {
    #[allow(dead_code)]
    pub entries: Vec<BootloaderEntry>,
}

#[derive(Debug, Deserialize, Clone, Eq, PartialEq)]
#[serde(rename_all = "camelCase")]
pub(crate) struct BootloaderEntry {
    #[allow(dead_code)]
    #[serde(rename = "type")]
    pub boot_type: SystemdBootloaderType,

    #[allow(dead_code)]
    pub kernel: String,

    #[allow(dead_code)]
    pub path: String,

    #[allow(dead_code)]
    pub cmdline: String,
}

#[derive(Debug, Deserialize, Clone, Eq, PartialEq, Display)]
pub(crate) enum SystemdBootloaderType {
    #[serde(rename = "uki-standalone")]
    #[strum(to_string = "uki-standalone")]
    UkiStandalone,

    #[serde(rename = "uki-config")]
    #[strum(to_string = "uki-config")]
    UkiConfig,

    #[serde(rename = "config")]
    #[strum(to_string = "config")]
    Config,

    #[serde(untagged)]
    #[strum(to_string = "{0}")]
    Unknown(String),
}

impl From<&Bootloader> for OsImageBootloader {
    fn from(bootloader: &Bootloader) -> Self {
        Self::new(
            OsImageBootloaderType::from(&bootloader.bootloader_type),
            bootloader
                .systemd_boot
                .as_ref()
                .map(OsImageSystemdBoot::from),
        )
    }
}

impl From<&BootloaderType> for OsImageBootloaderType {
    fn from(bootloader_type: &BootloaderType) -> Self {
        match bootloader_type {
            BootloaderType::SystemdBoot => Self::SystemdBoot,
            BootloaderType::Grub => Self::Grub,
            BootloaderType::EfitreeloaderMshvSystemdBoot => Self::EfitreeloaderMshvSystemdBoot,
            BootloaderType::Unknown(value) => Self::Unknown(value.clone()),
        }
    }
}

impl From<&SystemdBoot> for OsImageSystemdBoot {
    fn from(systemd_boot: &SystemdBoot) -> Self {
        Self::new(
            systemd_boot
                .entries
                .iter()
                .map(OsImageSystemdBootEntry::from)
                .collect(),
        )
    }
}

impl From<&BootloaderEntry> for OsImageSystemdBootEntry {
    fn from(entry: &BootloaderEntry) -> Self {
        Self::new(
            OsImageSystemdBootEntryType::from(&entry.boot_type),
            entry.kernel.clone(),
            PathBuf::from(&entry.path),
            entry.cmdline.clone(),
        )
    }
}

impl From<&SystemdBootloaderType> for OsImageSystemdBootEntryType {
    fn from(entry_type: &SystemdBootloaderType) -> Self {
        match entry_type {
            SystemdBootloaderType::UkiStandalone => Self::UkiStandalone,
            SystemdBootloaderType::UkiConfig => Self::UkiConfig,
            SystemdBootloaderType::Config => Self::Config,
            SystemdBootloaderType::Unknown(value) => Self::Unknown(value.clone()),
        }
    }
}

#[derive(Debug, Deserialize, Clone, Eq, PartialEq)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DiskInfo {
    /// Size of the disk in bytes.
    pub size: u64,

    /// Sector size of the disk in bytes.
    pub lba_size: u32,

    /// Type of partition table on the disk.
    #[serde(rename = "type")]
    pub partition_table_type: PartitionTableType,

    /// GPT region data, if applicable.
    #[serde(default)]
    pub gpt_regions: Vec<GptDiskRegion>,
}

#[derive(Debug, Deserialize, Clone, Eq, PartialEq, Display)]
pub(crate) enum PartitionTableType {
    #[serde(rename = "gpt")]
    #[strum(to_string = "gpt")]
    Gpt,

    #[serde(untagged)]
    #[strum(to_string = "{0}")]
    Unknown(String),
}

#[derive(Debug, Deserialize, Clone, Eq, PartialEq)]
#[serde(rename_all = "camelCase")]
pub(crate) struct GptDiskRegion {
    /// Details of the image file in the COSI tar.
    pub image: ImageFile,

    /// The type of region this image represents.
    #[serde(flatten)]
    pub region_type: GptRegionType,
}

#[derive(Debug, Deserialize, Clone, Eq, PartialEq, Display)]
#[serde(rename_all = "kebab-case", tag = "type")]
#[strum(serialize_all = "kebab-case")]
pub(crate) enum GptRegionType {
    /// Everything from offset 0 to the end of the primary GPT header and
    /// entries, including the protective MBR.
    PrimaryGpt,

    /// A partition as defined in the GPT partition entries.
    Partition {
        /// The partition number as defined by GPT (1-based index).
        number: u32,
    },

    #[serde(other)]
    Other,
}

#[derive(Debug, Deserialize, Clone, Eq, PartialEq)]
#[serde(rename_all = "camelCase")]
pub(crate) struct CompressionInfo {
    /// The power of 2 representing the window size used for ZSTD compression.
    /// The client will use this to determine the maximum window size for
    /// decompression.
    pub max_window_log: u32,
}

#[cfg(test)]
mod tests {
    use super::*;

    use std::path::Path;

    use serde_json::{json, Value};

    use crate::engine::EngineContext;

    const SAMPLE_SHA384: &str = "1d0f284efe3edea4b9ca3bd514fa134b17eae361ccc7a1eefeff801b9bd6604e01f21f6bf249ef030599f0c218f2ba8c";

    fn minimal_metadata() -> Value {
        json!({
            "version": "1.3",
            "osArch": "x86_64",
            "osRelease": "ID=test\nNAME=Test\n",
            "images": []
        })
    }

    #[test]
    fn test_metadata_version_deserialization() {
        fn parse_version(version_str: &str, expected_major: u32, expected_minor: u32) {
            let version: MetadataVersion = serde_json::from_str(version_str).unwrap();
            assert_eq!(version.major, expected_major);
            assert_eq!(version.minor, expected_minor);
        }

        parse_version(r#""1.0""#, 1, 0);
        parse_version(r#""1.1""#, 1, 1);
        parse_version(r#""1.3""#, 1, 3);
        parse_version(r#""1.4""#, 1, 4);
        parse_version(r#""2.0""#, 2, 0);
        parse_version(r#""2.1""#, 2, 1);
    }

    #[test]
    fn test_cosi_1_3_mshv_bootloader_context() {
        let metadata: CosiMetadata = serde_json::from_value(json!({
            "version": "1.3",
            "osArch": "x86_64",
            "osRelease": "ID=test\nNAME=Test\n",
            "osPackages": [],
            "images": [],
            "compression": { "maxWindowLog": 27 },
            "disk": {
                "size": 1048576,
                "lbaSize": 512,
                "type": "gpt",
                "gptRegions": [{
                    "type": "primary-gpt",
                    "image": {
                        "path": "images/gpt.raw.zst",
                        "compressedSize": 4096,
                        "uncompressedSize": 17408,
                        "sha384": SAMPLE_SHA384
                    }
                }]
            },
            "bootloader": {
                "type": "efitreeloader-mshv-systemd-boot",
                "systemdBoot": {
                    "entries": [{
                        "type": "uki-standalone",
                        "kernel": "vmlinuz",
                        "path": "EFI/Linux/image.efi",
                        "cmdline": "quiet"
                    }]
                }
            }
        }))
        .unwrap();
        metadata.validate().unwrap();

        let ctx = EngineContext {
            bootloader: metadata.bootloader(),
            ..Default::default()
        };
        let exposed = ctx.bootloader().unwrap();
        assert!(exposed.uses_mshv());
        assert!(metadata.is_uki());
        assert_eq!(
            exposed.bootloader_type(),
            &OsImageBootloaderType::EfitreeloaderMshvSystemdBoot
        );
        let entry = &exposed.systemd_boot().unwrap().entries()[0];
        assert_eq!(
            entry.entry_type(),
            &OsImageSystemdBootEntryType::UkiStandalone
        );
        assert_eq!(entry.kernel(), "vmlinuz");
        assert_eq!(entry.path(), Path::new("EFI/Linux/image.efi"));
        assert_eq!(entry.cmdline(), "quiet");
    }

    #[test]
    fn test_cosi_1_3_extension_metadata_deserialization() {
        let mut value = minimal_metadata();
        value["extensions"] = json!({
            "sysexts": [{
                "id": "node-tools",
                "image": {
                    "path": "images/extensions/node-tools.raw.zst",
                    "compressedSize": 4096,
                    "uncompressedSize": 16384,
                    "sha384": SAMPLE_SHA384,
                    "futureImageField": true
                },
                "uncompressedSha384": SAMPLE_SHA384,
                "futureExtensionField": "ignored"
            }],
            "confexts": [{
                "id": "node-defaults",
                "image": {
                    "path": "images/extensions/node-defaults.raw.zst",
                    "compressedSize": 1024,
                    "uncompressedSize": 8192,
                    "sha384": SAMPLE_SHA384
                },
                "uncompressedSha384": SAMPLE_SHA384,
                "path": "/var/lib/confexts/node-defaults.raw"
            }],
            "futureExtensionsField": {}
        });

        let metadata: CosiMetadata = serde_json::from_value(value).unwrap();
        let extensions = metadata.extensions.unwrap();
        let sysext = &extensions.sysexts[0];
        let confext = &extensions.confexts[0];

        assert_eq!(sysext.id, "node-tools");
        assert_eq!(
            sysext.image.path,
            Path::new("images/extensions/node-tools.raw.zst")
        );
        assert_eq!(sysext.image.compressed_size, 4096);
        assert_eq!(sysext.image.uncompressed_size, 16384);
        assert_eq!(sysext.image.sha384.as_str(), SAMPLE_SHA384);
        assert_eq!(sysext.uncompressed_sha384.as_str(), SAMPLE_SHA384);
        assert_eq!(sysext.path, None);
        assert_eq!(sysext.activation, ExtensionActivation::Automatic);

        assert_eq!(confext.id, "node-defaults");
        assert_eq!(
            confext.path.as_deref(),
            Some(Path::new("/var/lib/confexts/node-defaults.raw"))
        );
        assert_eq!(confext.activation, ExtensionActivation::Automatic);
    }

    #[test]
    fn test_cosi_1_4_extension_activation_deserialization() {
        let extension = |id: &str, activation: Option<&str>| {
            let mut value = json!({
                "id": id,
                "image": {
                    "path": format!("images/extensions/{id}.raw.zst"),
                    "compressedSize": 4096,
                    "uncompressedSize": 16384,
                    "sha384": SAMPLE_SHA384
                },
                "uncompressedSha384": SAMPLE_SHA384,
                "futureExtensionField": true
            });

            if let Some(activation) = activation {
                value["activation"] = json!(activation);
            }

            value
        };
        let mut value = minimal_metadata();
        value["version"] = json!("1.4");
        value["extensions"] = json!({
            "sysexts": [
                extension("default", None),
                extension("automatic", Some("automatic")),
                extension("explicit", Some("explicit"))
            ]
        });

        let metadata: CosiMetadata = serde_json::from_value(value).unwrap();
        let sysexts = metadata.extensions.unwrap().sysexts;

        assert_eq!(sysexts[0].activation, ExtensionActivation::Automatic);
        assert_eq!(sysexts[1].activation, ExtensionActivation::Automatic);
        assert_eq!(sysexts[2].activation, ExtensionActivation::Explicit);
    }

    #[test]
    fn test_cosi_1_4_extension_activation_rejects_invalid_values() {
        for activation in [json!("future"), json!(true), Value::Null] {
            let mut value = minimal_metadata();
            value["version"] = json!("1.4");
            value["extensions"] = json!({
                "sysexts": [{
                    "id": "node-tools",
                    "image": {
                        "path": "images/extensions/node-tools.raw.zst",
                        "compressedSize": 4096,
                        "uncompressedSize": 16384,
                        "sha384": SAMPLE_SHA384
                    },
                    "uncompressedSha384": SAMPLE_SHA384,
                    "activation": activation
                }]
            });

            serde_json::from_value::<CosiMetadata>(value).unwrap_err();
        }
    }

    #[test]
    fn test_cosi_1_3_absent_and_empty_extensions() {
        let metadata: CosiMetadata = serde_json::from_value(minimal_metadata()).unwrap();
        assert_eq!(metadata.extensions, None);

        for extensions in [json!({}), json!({"sysexts": [], "confexts": []})] {
            let mut value = minimal_metadata();
            value["extensions"] = extensions;

            let metadata: CosiMetadata = serde_json::from_value(value).unwrap();
            let extensions = metadata.extensions.unwrap();
            assert!(extensions.sysexts.is_empty());
            assert!(extensions.confexts.is_empty());
        }
    }

    #[test]
    fn test_cosi_1_3_extension_required_fields() {
        let extension = json!({
            "id": "node-tools",
            "image": {
                "path": "images/extensions/node-tools.raw.zst",
                "compressedSize": 4096,
                "uncompressedSize": 16384,
                "sha384": SAMPLE_SHA384
            },
            "uncompressedSha384": SAMPLE_SHA384
        });

        for field in ["id", "image", "uncompressedSha384"] {
            let mut invalid_extension = extension.clone();
            invalid_extension.as_object_mut().unwrap().remove(field);

            let mut value = minimal_metadata();
            value["extensions"] = json!({"sysexts": [invalid_extension]});
            serde_json::from_value::<CosiMetadata>(value).unwrap_err();
        }

        let mut value = minimal_metadata();
        value["extensions"] = json!({
            "sysexts": [{
                "id": "node-tools",
                "image": extension["image"].clone(),
                "uncompressedSha384": "not-a-sha384"
            }]
        });
        serde_json::from_value::<CosiMetadata>(value).unwrap_err();
    }

    #[test]
    fn test_unknown_bootloader_values_are_preserved() {
        let bootloader: Bootloader = serde_json::from_value(json!({
            "type": "future-bootloader",
            "systemdBoot": {
                "entries": [{
                    "type": "future-entry",
                    "kernel": "vmlinuz",
                    "path": "loader/entries/future.conf",
                    "cmdline": "quiet"
                }]
            }
        }))
        .unwrap();

        let exposed = OsImageBootloader::from(&bootloader);
        assert_eq!(
            exposed.bootloader_type(),
            &OsImageBootloaderType::Unknown("future-bootloader".to_string())
        );
        assert_eq!(
            exposed.systemd_boot().unwrap().entries()[0].entry_type(),
            &OsImageSystemdBootEntryType::Unknown("future-entry".to_string())
        );
    }

    #[test]
    fn test_metadata_version_deserialization_invalid() {
        fn assert_invalid_version(version_str: &str) {
            serde_json::from_str::<MetadataVersion>(version_str).unwrap_err();
        }

        assert_invalid_version(r#""1""#);
        assert_invalid_version(r#""1.0.0""#);
        assert_invalid_version(r#""abcd.efgh""#);
        assert_invalid_version(r#""hello there""#);
    }

    fn mock_image_file() -> ImageFile {
        ImageFile {
            path: PathBuf::from("/path/to/image"),
            compressed_size: 50,
            uncompressed_size: 100,
            sha384: Sha384Hash::from("sample_sha384"),
        }
    }

    #[test]
    fn test_get_esp_filesystem() {
        let mut metadata = CosiMetadata {
            version: KnownMetadataVersion::V1_0.as_version(),
            os_arch: SystemArchitecture::Amd64,
            os_release: OsRelease::default(),
            images: vec![], // Empty images
            ..Default::default()
        };

        // No images
        assert_eq!(
            metadata.get_esp_filesystem().unwrap_err().to_string(),
            "Expected exactly one ESP filesystem image, found 0"
        );

        // Two images, neither is ESP
        metadata.images = vec![
            Image {
                file: mock_image_file(),
                mount_point: PathBuf::from("/mnt"),
                fs_type: OsImageFileSystemType::Ext4,
                fs_uuid: OsUuid::Uuid(Uuid::new_v4()),
                part_type: DiscoverablePartitionType::LinuxGeneric,
                verity: None,
            },
            Image {
                file: mock_image_file(),
                mount_point: PathBuf::from("/var"),
                fs_type: OsImageFileSystemType::Ext4,
                fs_uuid: OsUuid::Uuid(Uuid::new_v4()),
                part_type: DiscoverablePartitionType::LinuxGeneric,
                verity: None,
            },
        ];

        assert_eq!(
            metadata.get_esp_filesystem().unwrap_err().to_string(),
            "Expected exactly one ESP filesystem image, found 0"
        );

        // Three images, one is ESP
        let esp_img = Image {
            file: mock_image_file(),
            mount_point: PathBuf::from("/boot/efi"),
            fs_type: OsImageFileSystemType::Vfat,
            fs_uuid: OsUuid::Uuid(Uuid::new_v4()),
            part_type: DiscoverablePartitionType::Esp,
            verity: None,
        };
        metadata.images.push(esp_img.clone());
        assert_eq!(metadata.get_esp_filesystem().unwrap(), &esp_img);

        // Four images, two are ESP
        metadata.images.push(Image {
            file: mock_image_file(),
            mount_point: PathBuf::from("/boot/efi2"),
            fs_type: OsImageFileSystemType::Vfat,
            fs_uuid: OsUuid::Uuid(Uuid::new_v4()),
            part_type: DiscoverablePartitionType::Esp,
            verity: None,
        });
        assert_eq!(
            metadata.get_esp_filesystem().unwrap_err().to_string(),
            "Expected exactly one ESP filesystem image, found 2"
        );
    }

    #[test]
    fn test_get_regular_filesystems() {
        let mut metadata = CosiMetadata {
            version: KnownMetadataVersion::V1_0.as_version(),
            os_arch: SystemArchitecture::Amd64,
            os_release: OsRelease::default(),
            images: vec![], // Empty images
            ..Default::default()
        };

        // No images
        assert_eq!(metadata.get_regular_filesystems().count(), 0);

        // Two images, neither is ESP
        metadata.images = vec![
            Image {
                file: mock_image_file(),
                mount_point: PathBuf::from("/mnt"),
                fs_type: OsImageFileSystemType::Ext4,
                fs_uuid: OsUuid::Uuid(Uuid::new_v4()),
                part_type: DiscoverablePartitionType::LinuxGeneric,
                verity: None,
            },
            Image {
                file: mock_image_file(),
                mount_point: PathBuf::from("/var"),
                fs_type: OsImageFileSystemType::Ext4,
                fs_uuid: OsUuid::Uuid(Uuid::new_v4()),
                part_type: DiscoverablePartitionType::LinuxGeneric,
                verity: None,
            },
        ];
        assert_eq!(metadata.get_regular_filesystems().count(), 2);

        // Three images, one is ESP
        metadata.images.push(Image {
            file: mock_image_file(),
            mount_point: PathBuf::from("/boot/efi"),
            fs_type: OsImageFileSystemType::Vfat,
            fs_uuid: OsUuid::Uuid(Uuid::new_v4()),
            part_type: DiscoverablePartitionType::Esp,
            verity: None,
        });
        assert_eq!(metadata.get_regular_filesystems().count(), 2);

        // Four images, two are ESP
        metadata.images.push(Image {
            file: mock_image_file(),
            mount_point: PathBuf::from("/boot/efi2"),
            fs_type: OsImageFileSystemType::Vfat,
            fs_uuid: OsUuid::Uuid(Uuid::new_v4()),
            part_type: DiscoverablePartitionType::Esp,
            verity: None,
        });
        assert_eq!(metadata.get_regular_filesystems().count(), 2);

        // Two images, both are ESP
        metadata.images = vec![
            Image {
                file: mock_image_file(),
                mount_point: PathBuf::from("/boot/efi"),
                fs_type: OsImageFileSystemType::Vfat,
                fs_uuid: OsUuid::Uuid(Uuid::new_v4()),
                part_type: DiscoverablePartitionType::Esp,
                verity: None,
            },
            Image {
                file: mock_image_file(),
                mount_point: PathBuf::from("/boot/efi2"),
                fs_type: OsImageFileSystemType::Vfat,
                fs_uuid: OsUuid::Uuid(Uuid::new_v4()),
                part_type: DiscoverablePartitionType::Esp,
                verity: None,
            },
        ];
        assert_eq!(metadata.get_regular_filesystems().count(), 0);
    }

    #[test]
    fn test_noarch_os_packages() {
        let noarch_os_package_json = r#"
        {
            "name": "package1",
            "version": "1.0.0",
            "arch": "noarch"
        }
        "#;
        let _noarch_os_package: OsPackage = serde_json::from_str(noarch_os_package_json).unwrap();

        let amd64_os_package_json = r#"
        {
            "name": "package1",
            "version": "1.0.0",
            "arch": "x86_64"
        }
        "#;
        let _amd64_os_package: OsPackage = serde_json::from_str(amd64_os_package_json).unwrap();

        let amd64_os_package_json = r#"
        {
            "name": "package1",
            "version": "1.0.0",
            "arch": "amd64"
        }
        "#;
        let _amd64_os_package: OsPackage = serde_json::from_str(amd64_os_package_json).unwrap();

        let none_os_package_json = r#"
        {
            "name": "gpg-pubkey",
            "version": "3135ce90",
            "release": "5e6fda74",
            "arch": "(none)"
        }
        "#;
        let _none_os_package: OsPackage = serde_json::from_str(none_os_package_json).unwrap();
    }

    #[test]
    fn test_extraneous_fields_deserialization() {
        // Ensure that unknown fields are ignored by serde for all objects we deserialize.
        // This helps with forward-compatibility when the COSI spec adds new fields.
        let metadata_with_extras = json!({
            "version": "1.1",
            "osArch": "amd64",
            "osRelease": "ID=azurelinux\nVERSION_ID=3.0\n",
            "images": [
                {
                    "image": {
                        "path": "/path/to/image1",
                        "compressedSize": 100,
                        "uncompressedSize": 200,
                        "sha384": SAMPLE_SHA384,
                        "unknownImageField": {"nested": true}
                    },
                    "mountPoint": "/mnt",
                    "fsType": "ext4",
                    "fsUuid": "550e8400-e29b-41d4-a716-446655440000",
                    "partType": "linux-generic",
                    "verity": {
                        "image": {
                            "path": "/path/to/verity1",
                            "compressedSize": 50,
                            "uncompressedSize": 100,
                            "sha384": SAMPLE_SHA384,
                            "unknownVerityImageField": 123
                        },
                        "roothash": "abcd",
                        "unknownVerityField": "ignored"
                    },
                    "unknownImageObjField": [1, 2, 3]
                }
            ],
            "osPackages": [
                {
                    "name": "bash",
                    "version": "1.0.0",
                    "release": "1",
                    "arch": "noarch",
                    "unknownOsPackageField": "ignored"
                }
            ],
            "bootloader": {
                "type": "systemd-boot",
                "systemdBoot": {
                    "entries": [
                        {
                            "type": "uki-standalone",
                            "kernel": "vmlinuz",
                            "path": "EFI/Linux/uki.efi",
                            "cmdline": "quiet",
                            "unknownBootEntryField": {"k": "v"}
                        }
                    ],
                    "unknownSystemdBootField": true
                },
                "unknownBootloaderField": "ignored"
            },
            "hostConfigurationTemplate": "ignored",
            "unknownTopLevelField": {"future": "field"}
        });

        // This unwrap ensures deserialization succeeds even with extra fields.
        // The validate call ensures we don't accidentally construct a shape that can't be used.
        let metadata: CosiMetadata = serde_json::from_value(metadata_with_extras).unwrap();
        metadata.validate().unwrap();
    }

    #[test]
    fn test_is_uki() {
        fn parse(value: Value) -> CosiMetadata {
            serde_json::from_value(value).unwrap()
        }

        // Base COSI metadata (v1.1) with a standalone UKI as the first systemd-boot entry.
        let base = json!({
            "version": "1.1",
            "osArch": "amd64",
            "osRelease": "ID=azurelinux\nVERSION_ID=3.0\n",
            "images": [],
            "osPackages": [
                {
                    "name": "bash",
                    "version": "1.0.0",
                    "release": "1",
                    "arch": "noarch"
                }
            ],
            "bootloader": {
                "type": "systemd-boot",
                "systemdBoot": {
                    "entries": [
                        {
                            "type": "uki-standalone",
                            "kernel": "vmlinuz",
                            "path": "EFI/Linux/uki.efi",
                            "cmdline": "quiet"
                        }
                    ]
                }
            }
        });

        assert!(parse(base.clone()).is_uki());

        // No bootloader => false.
        let mut no_bootloader = base.clone();
        no_bootloader.as_object_mut().unwrap().remove("bootloader");
        assert!(!parse(no_bootloader).is_uki());

        // No systemdBoot section => false.
        let mut no_systemd_boot = base.clone();
        no_systemd_boot["bootloader"]
            .as_object_mut()
            .unwrap()
            .remove("systemdBoot");
        assert!(!parse(no_systemd_boot).is_uki());

        // Empty entries => false.
        let mut empty_entries = base.clone();
        empty_entries["bootloader"]["systemdBoot"]["entries"] = json!([]);
        assert!(!parse(empty_entries).is_uki());

        // First entry is not uki-standalone => false.
        let mut first_not_uki = base.clone();
        first_not_uki["bootloader"]["systemdBoot"]["entries"][0]["type"] = json!("config");
        assert!(!parse(first_not_uki).is_uki());

        // Only the FIRST entry is considered.
        // If first is not uki-standalone but later entries are, result is still false.
        let mut second_is_uki = base.clone();
        second_is_uki["bootloader"]["systemdBoot"]["entries"] = json!([
            {
                "type": "config",
                "kernel": "vmlinuz",
                "path": "EFI/Linux/other.efi",
                "cmdline": "quiet"
            },
            {
                "type": "uki-standalone",
                "kernel": "vmlinuz",
                "path": "EFI/Linux/uki.efi",
                "cmdline": "quiet"
            }
        ]);
        assert!(!parse(second_is_uki).is_uki());
    }
}
