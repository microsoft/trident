//! Opt-in OCI signature verification with an isolated Notation trust store and strict policy.

use std::path::PathBuf;

use oci_client::Reference;
use serde_json::json;
use tailor_core::ResolveError;
use tokio::{fs, process::Command};

#[derive(Debug, Clone)]
pub(crate) struct NotationVerifier {
    tool: PathBuf,
    cert: PathBuf,
}

impl NotationVerifier {
    pub(crate) fn new(tool: PathBuf, cert: PathBuf) -> Self {
        Self { tool, cert }
    }

    pub(crate) async fn verify(&self, image: &Reference, digest: &str) -> Result<(), ResolveError> {
        let repository = format!("{}/{}", image.registry(), image.repository());
        let reference = format!("{repository}@{digest}");
        let error = |detail: String| ResolveError::Registry {
            reference: reference.clone(),
            detail,
        };
        let preparation_error =
            |err| error(format!("failed to prepare Notation verification: {err}"));
        let config = tempfile::Builder::new()
            .prefix("tailor-notation-")
            .tempdir()
            .map_err(preparation_error)?;
        let cert_dir = config.path().join("truststore/x509/ca/tailor");
        fs::create_dir_all(&cert_dir)
            .await
            .map_err(preparation_error)?;
        fs::copy(&self.cert, cert_dir.join("root.crt"))
            .await
            .map_err(preparation_error)?;
        let policy = json!({
            "version": "1.0",
            "trustPolicies": [{
                "name": "tailor",
                "registryScopes": [repository],
                "signatureVerification": {"level": "strict"},
                "trustStores": ["ca:tailor"],
                "trustedIdentities": ["*"]
            }]
        });
        fs::write(config.path().join("trustpolicy.json"), policy.to_string())
            .await
            .map_err(preparation_error)?;

        let output = Command::new(&self.tool)
            .arg("verify")
            .arg(&reference)
            .env("NOTATION_CONFIG", config.path())
            .env("NOTATION_LIBEXEC", config.path())
            .env("NOTATION_CACHE", config.path().join("cache"))
            .kill_on_drop(true)
            .output()
            .await
            .map_err(|err| {
                error(format!(
                    "failed to execute Notation tool '{}': {err}",
                    self.tool.display(),
                ))
            })?;
        if !output.status.success() {
            return Err(error(format!(
                "Notation signature verification failed ({}): {}",
                output.status,
                String::from_utf8_lossy(&output.stderr).trim(),
            )));
        }
        tracing::debug!("Verified Notation signature for {reference}");
        Ok(())
    }
}

#[cfg(all(test, unix))]
mod tests {
    use std::{fs, os::unix::fs::PermissionsExt};

    use super::*;

    fn verifier(script: &str) -> (tempfile::TempDir, NotationVerifier) {
        let dir = tempfile::tempdir().unwrap();
        let tool = dir.path().join("notation");
        let cert = dir.path().join("trusted.crt");
        fs::write(&tool, format!("#!/bin/sh\nset -eu\n{script}\n")).unwrap();
        fs::set_permissions(&tool, fs::Permissions::from_mode(0o755)).unwrap();
        fs::write(&cert, b"supplied certificate").unwrap();
        let verifier = NotationVerifier::new(tool, cert);
        (dir, verifier)
    }

    fn image() -> Reference {
        "registry.example/base:latest".parse().unwrap()
    }

    #[tokio::test]
    async fn uses_digest_and_supplied_certificate_with_an_isolated_strict_policy() {
        let (dir, verifier) = verifier(
            r#"printf '%s\n' "$@" > "$0.args"
cp "$NOTATION_CONFIG/trustpolicy.json" "$0.policy"
cp "$NOTATION_CONFIG/truststore/x509/ca/tailor/root.crt" "$0.cert"
printf '%s\n' "$NOTATION_CONFIG" > "$0.config"
test "$NOTATION_CONFIG" = "$NOTATION_LIBEXEC"
test "$NOTATION_CACHE" = "$NOTATION_CONFIG/cache""#,
        );
        let digest = format!("sha256:{}", "a".repeat(64));
        verifier.verify(&image(), &digest).await.unwrap();

        assert_eq!(
            fs::read_to_string(dir.path().join("notation.args")).unwrap(),
            format!("verify\nregistry.example/base@{digest}\n"),
        );
        assert_eq!(
            fs::read(dir.path().join("notation.cert")).unwrap(),
            b"supplied certificate",
        );
        let policy: serde_json::Value =
            serde_json::from_slice(&fs::read(dir.path().join("notation.policy")).unwrap()).unwrap();
        let policies = policy["trustPolicies"].as_array().unwrap();
        assert_eq!(policies.len(), 1);
        assert_eq!(
            policies[0]["registryScopes"],
            json!(["registry.example/base"])
        );
        assert_eq!(policies[0]["signatureVerification"]["level"], "strict");
        assert_eq!(policies[0]["trustStores"], json!(["ca:tailor"]));
        let config = fs::read_to_string(dir.path().join("notation.config")).unwrap();
        assert!(!std::path::Path::new(config.trim()).exists());
    }

    #[tokio::test]
    async fn propagates_signature_rejection() {
        let (_dir, verifier) = verifier("echo 'untrusted signature' >&2\nexit 1");
        let err = verifier.verify(&image(), "sha256:abcd").await.unwrap_err();
        assert!(
            err.to_string()
                .contains("Notation signature verification failed")
        );
        assert!(err.to_string().contains("untrusted signature"));
    }

    #[tokio::test]
    async fn fails_when_the_tool_or_certificate_is_missing() {
        let (_dir, mut verifier) = verifier("exit 0");
        verifier.tool.set_file_name("missing-notation");
        let err = verifier.verify(&image(), "sha256:abcd").await.unwrap_err();
        assert!(err.to_string().contains("failed to execute Notation tool"));

        verifier.cert.set_file_name("missing.crt");
        let err = verifier.verify(&image(), "sha256:abcd").await.unwrap_err();
        assert!(
            err.to_string()
                .contains("failed to prepare Notation verification")
        );
    }
}
