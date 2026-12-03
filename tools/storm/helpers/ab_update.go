package helpers

import (
	"context"
	"fmt"
	"net/http"
	"os"
	"path"
	"regexp"
	"strings"
	"time"

	"github.com/microsoft/storm"

	"github.com/sirupsen/logrus"
	"golang.org/x/crypto/ssh"
	"gopkg.in/yaml.v3"
	"oras.land/oras-go/v2"
	"oras.land/oras-go/v2/content/file"
	"oras.land/oras-go/v2/registry/remote"

	stormdiagnostics "tridenttools/storm/utils/diagnostics"
	stormretry "tridenttools/storm/utils/retry"
	stormsha384 "tridenttools/storm/utils/sha384"
	stormsshclient "tridenttools/storm/utils/ssh/client"
	stormsshconfig "tridenttools/storm/utils/ssh/config"
	stormsftp "tridenttools/storm/utils/ssh/sftp"
	"tridenttools/storm/utils/trident"
	stormtrident "tridenttools/storm/utils/trident"
)

type AbUpdateHelper struct {
	args struct {
		stormsshconfig.SshCliSettings `embed:""`
		trident.RuntimeCliSettings    `embed:""`
		TridentConfig                 string   `short:"c" required:"" help:"File name of the custom read-write Trident config on the host to point Trident to."`
		Version                       string   `short:"v" required:"" help:"Version of the Trident image to use for the A/B update."`
		StageAbUpdate                 bool     `short:"s" help:"Controls whether A/B update should be staged."`
		FinalizeAbUpdate              bool     `short:"f" help:"Controls whether A/B update should be finalized."`
		EnvVars                       []string `short:"e" help:"Environment variables. Multiple vars can be passed as a list of comma-separated strings, or this flag can be used multiple times. Each var should include the env var name, i.e. HTTPS_PROXY=http://0.0.0.0."`
		ExpectFailedCommit            bool     `help:"Controls whether this test treats failed commits as successful." default:"false"`
		ForcedRollback                bool     `help:"Controls whether this test includes a forced auto-rollback during A/B update." default:"false"`
	}

	client *ssh.Client
	config map[string]interface{}
	bootID string
}

func (h AbUpdateHelper) Name() string {
	return "ab-update"
}

func (h *AbUpdateHelper) Args() any {
	return &h.args
}

func (h *AbUpdateHelper) RegisterTestCases(r storm.TestRegistrar) error {
	r.RegisterTestCase("get-config", h.getHostConfig)
	r.RegisterTestCase("update-hc", h.updateHostConfig)
	r.RegisterTestCase("trigger-update", h.triggerTridentUpdate)
	r.RegisterTestCase("check-trident-service", h.checkTridentService)
	r.RegisterTestCase("check-diagnostics", h.checkDiagnostics)
	return nil
}

func (h *AbUpdateHelper) getHostConfig(tc storm.TestCase) error {
	if h.args.TridentRuntimeType == trident.RuntimeTypeNone {
		return fmt.Errorf("environment %s is not supported", h.args.TridentRuntimeType)
	}

	var err error
	h.client, err = stormsshclient.OpenSshClient(h.args.SshCliSettings)
	if err != nil {
		tc.Error(err)
	}

	tc.SuiteCleanup(func() {
		if h.client != nil {
			h.client.Close()
		}
	})

	out, err := stormtrident.InvokeTrident(h.args.TridentRuntimeType, h.client, h.args.EnvVars, "get configuration")
	if err != nil {
		return fmt.Errorf("failed to invoke Trident: %w", err)
	}

	if err := out.Check(); err != nil {
		return fmt.Errorf("failed to run trident to get host config: %w", err)
	}

	logrus.Debugf("Trident stdout:\n%s", out.Stdout)
	logrus.Debugf("Trident stderr:\n%s", out.Stderr)

	err = yaml.Unmarshal([]byte(out.Stdout), &h.config)
	if err != nil {
		return fmt.Errorf("failed to unmarshal YAML: %w", err)
	}
	logrus.Infof("Trident configuration: %v", h.config)

	return nil
}

func (h *AbUpdateHelper) updateHostConfig(tc storm.TestCase) error {
	if !h.args.StageAbUpdate {
		tc.Skip("Staging not requested")
	}

	// Handle auto-rollback settings if configured
	h.handleAutoRollback(tc)

	// Extract the OLD URL from the configuration
	oldUrl, ok := h.config["image"].(map[string]interface{})["url"].(string)
	if !ok {
		return fmt.Errorf("failed to get old image URL from configuration")
	}

	logrus.Infof("Old image URL: %s", oldUrl)

	// Extract the base name of the image URL
	base := path.Base(oldUrl)
	if base == "" {
		return fmt.Errorf("failed to get base name from URL: %s", oldUrl)
	}

	// Then extract everything but the base by removing it as a suffix
	urlPath, ok := strings.CutSuffix(oldUrl, base)
	if !ok {
		return fmt.Errorf("failed to remove suffix '%s' from URL '%s'", base, oldUrl)
	}

	logrus.Debugf("Base name: %s", base)

	// Match form <repository>:v<build ID>.<config>.<deployment env>.<version number>
	matches_oci := regexp.MustCompile(`^(.+):v(\d+)\.(.+)\.(.+)\.(\d+)$`).FindStringSubmatch(base)
	// Match form <name>_v<version number>.<file extension> (note that "_v<version number>" is optional)
	matches := regexp.MustCompile(`^(.*?)(_v\d+)?\.(.+)$`).FindStringSubmatch(base)

	var newCosiName string

	if strings.HasPrefix(oldUrl, "oci://") && len(matches_oci) == 6 {
		name := matches_oci[1]
		buildId := matches_oci[2]
		config := matches_oci[3]
		deploymentEnv := matches_oci[4]
		newCosiName = fmt.Sprintf("%s:v%s.%s.%s.%s", name, buildId, config, deploymentEnv, h.args.Version)
	} else if len(matches) == 4 {
		name := matches[1]
		ext := matches[3]
		newCosiName = fmt.Sprintf("%s_v%s.%s", name, h.args.Version, ext)
	} else {
		return fmt.Errorf("failed to parse image name: %s", base)
	}

	newUrl := fmt.Sprintf("%s%s", urlPath, newCosiName)
	logrus.Infof("New image URL: %s", newUrl)

	logrus.Infof("Checking if new image URL is accessible...")
	err := checkUrlIsAccessible(newUrl)
	if err != nil {
		logrus.WithError(err).Errorf("New image URL is not accessible: %s (continuing)", newUrl)
	} else {
		logrus.Infof("New image URL is accessible")
	}

	// Update the image URL in the configuration
	h.config["image"].(map[string]any)["url"] = newUrl
	h.config["image"].(map[string]any)["sha384"] = "ignored"

	// Set the config to NOT self-upgrade
	internalParams, ok := h.config["internalParams"].(map[string]any)
	if !ok {
		internalParams = make(map[string]any)
		h.config["internalParams"] = internalParams
	}
	internalParams["selfUpgradeTrident"] = false

	// Delete the storage section from the config, not needed for A/B update
	delete(h.config, "storage")

	// Update the sysext and confext files.
	osConfig, ok := h.config["os"].(map[string]interface{})
	if ok {
		err := updateExtensions(osConfig)
		if err != nil {
			return fmt.Errorf("failed to update extensions in Host Configuration: %w", err)
		}
	}

	hc_yaml, err := yaml.Marshal(h.config)
	if err != nil {
		return fmt.Errorf("failed to marshal YAML: %w", err)
	}

	sftpClient, err := stormsftp.NewSftpSudoClient(h.client)
	if err != nil {
		return fmt.Errorf("failed to create SudoSFTP client: %w", err)
	}
	defer sftpClient.Close()

	// Ensure the cosi file exists
	err = sftpClient.MkdirAll(path.Dir(h.args.TridentConfig))
	if err != nil {
		return fmt.Errorf("failed to create directory for new Host Config file: %w", err)
	}

	file, err := sftpClient.Create(h.args.TridentConfig)
	if err != nil {
		return fmt.Errorf("failed to create new Host Config file: %w", err)
	}
	defer file.Close()

	_, err = file.Write(hc_yaml)
	if err != nil {
		return fmt.Errorf("failed to write new Host Config file: %w", err)
	}

	err = file.Chmod(0644)
	if err != nil {
		return fmt.Errorf("failed to change permissions of new Host Config file: %w", err)
	}

	err = file.Chown(0, 0)
	if err != nil {
		return fmt.Errorf("failed to change ownership of new Host Config file: %w", err)
	}

	return nil
}

// If ForcedRollback is configured, failing health checks are added to
// the Host Configuration:
//   - a script that returns non-zero
//   - a systemd check that is configured for 2 non-existent services
//
// These expected failures are verified by tests/e2e_tests/rollback_test.py
// after the update finishes.
//
// If ForcedRollback is not configured, this function ensures that the
// above health checks are removed if they exist.
func (h *AbUpdateHelper) handleAutoRollback(tc storm.TestCase) error {
	systemdCheckName := "check-non-existent-service-to-invoke-rollback"
	scriptCheckName := "invoke-rollback-from-script"

	if h.args.ForcedRollback {
		if _, ok := h.config["health"].(map[string]interface{}); !ok {
			h.config["health"] = map[string]interface{}{}
		}
		if _, ok := h.config["health"].(map[string]interface{})["checks"].([]interface{}); !ok {
			h.config["health"].(map[string]interface{})["checks"] = make([]interface{}, 0)
		}

		// Add a script health check that always fails during A/B update to trigger auto-rollback
		h.config["health"].(map[string]interface{})["checks"] = append(
			h.config["health"].(map[string]interface{})["checks"].([]interface{}),
			map[string]interface{}{
				"content": "exit 1",
				"runOn":   []string{"ab-update"},
				"name":    scriptCheckName,
			},
		)

		// Add a systemd health check that always fails during A/B update to trigger auto-rollback
		h.config["health"].(map[string]interface{})["checks"] = append(
			h.config["health"].(map[string]interface{})["checks"].([]interface{}),
			map[string]interface{}{
				"runOn":           []string{"ab-update"},
				"name":            systemdCheckName,
				"systemdServices": []string{"non-existent-service1", "non-existent-service2"},
				"timeoutSeconds":  30,
			},
		)
	} else {
		// Remove check-non-existent-service-to-invoke-rollback and
		// invoke-rollback-from-script checks if they exist
		if health, ok := h.config["health"].(map[string]interface{}); ok {
			if checks, ok := health["checks"].([]interface{}); ok {
				newChecks := make([]interface{}, 0)
				for _, check := range checks {
					checkMap, ok := check.(map[string]interface{})
					if !ok {
						newChecks = append(newChecks, check)
						continue
					}
					name, ok := checkMap["name"].(string)
					if !ok {
						newChecks = append(newChecks, check)
						continue
					}
					if name == systemdCheckName || name == scriptCheckName {
						continue
					}
					newChecks = append(newChecks, check)
				}
				health["checks"] = newChecks
			}
		}
	}
	return nil
}

func (h *AbUpdateHelper) triggerTridentUpdate(tc storm.TestCase) error {
	if h.args.FinalizeAbUpdate {
		bootID, err := stormsshclient.CommandOutput(h.client, "cat /proc/sys/kernel/random/boot_id")
		if err != nil {
			return fmt.Errorf("failed to read pre-update boot ID: %w", err)
		}
		h.bootID = strings.TrimSpace(bootID)
		if h.bootID == "" {
			return fmt.Errorf("pre-update boot ID is empty")
		}
	}

	allowedOperations := make([]string, 0)

	updateCmd := "update"
	if h.args.TridentRuntimeType == trident.RuntimeTypeHost {
		updateCmd = "grpc-client update"
	}

	if h.args.StageAbUpdate {
		logrus.Infof("Allowed operations: stage")
		allowedOperations = append(allowedOperations, "stage")
	}

	if h.args.FinalizeAbUpdate {
		logrus.Infof("Allowed operations: finalize")
		allowedOperations = append(allowedOperations, "finalize")
	}

	args := fmt.Sprintf(
		"%s -v trace %s --allowed-operations %s",
		updateCmd,
		path.Join(h.args.TridentRuntimeType.HostPath(), h.args.TridentConfig),
		strings.Join(allowedOperations, ","),
	)

	file, err := stormsshclient.CommandOutput(h.client, fmt.Sprintf("sudo cat %s", h.args.TridentConfig))
	if err != nil {
		return fmt.Errorf("failed to read new Host Config file: %w", err)
	}

	logrus.Debugf("Trident config file:\n%s", file)

	for i := 1; ; i++ {
		logrus.Infof("Invoking Trident attempt #%d with args: %s", i, args)

		out, err := stormtrident.InvokeTrident(h.args.TridentRuntimeType, h.client, h.args.EnvVars, args)
		logrus.Tracef("Trident '%s' details: %s; %s", args, err, out.Report())

		// If this is not staging only, check and exit if reboot message found in output
		if h.args.FinalizeAbUpdate && strings.Contains(out.Stderr, trident.REBOOTING_LOG_MESSAGE) {
			logrus.Infof("Host reboot requested")
			break
		}
		// Errors that occur without the reboot message are a test failure
		if err != nil {
			return fmt.Errorf("failed to invoke Trident: %w", err)
		}
		// If only staging, check for staging success message in output
		if !h.args.FinalizeAbUpdate && out.Status == 0 && strings.Contains(out.Stderr, "Staging of A/B update succeeded") {
			logrus.Infof("Staging of A/B update succeeded")
			break
		}
		// Check for specific failure case representing a retry e2e scenario
		if out.Status == 2 && strings.Contains(out.Stderr, "Failed to run post-configure script 'fail-on-the-first-run'") {
			logrus.Infof("Detected intentional failure. Re-running...")
			continue
		}
		// Any case where we end up here is a failure, fail the test
		tc.Fail(fmt.Sprintf("Trident update failed with status %d", out.Status))
	}

	// On success close the client because the host will reboot into the new OS.
	h.client.Close()
	h.client = nil

	return nil
}

func (h *AbUpdateHelper) checkTridentService(tc storm.TestCase) error {
	if h.args.TridentRuntimeType == trident.RuntimeTypeNone {
		tc.Skip("No Trident environment specified")
	}

	expectSuccessfulCommit := !h.args.ExpectFailedCommit
	ctx, cancel := context.WithTimeout(tc.Context(), h.args.TimeoutDuration())
	defer cancel()

	client, err := stormretry.RetryContext[ssh.Client](
		ctx,
		5*time.Second,
		func(ctx context.Context, _ int) (*ssh.Client, error) {
			attemptCtx, cancel := context.WithTimeout(ctx, 30*time.Second)
			defer cancel()
			deadline, _ := attemptCtx.Deadline()

			client, err := stormsshclient.OpenSshClientContext(attemptCtx, h.args.SshCliSettings)
			if err != nil {
				return nil, err
			}
			stop := context.AfterFunc(attemptCtx, func() { _ = client.Close() })
			defer stop()

			if h.args.FinalizeAbUpdate {
				bootID, err := stormsshclient.CommandOutput(client, "cat /proc/sys/kernel/random/boot_id")
				if err != nil {
					client.Close()
					return nil, err
				}
				if strings.TrimSpace(bootID) == "" || strings.TrimSpace(bootID) == h.bootID {
					client.Close()
					return nil, fmt.Errorf("host has not entered a new boot")
				}
			}

			if err := stormtrident.CheckTridentService(
				client,
				h.args.TridentRuntimeType,
				time.Until(deadline),
				expectSuccessfulCommit,
			); err != nil {
				client.Close()
				return nil, err
			}

			if !stop() {
				client.Close()
				return nil, fmt.Errorf("SSH validation attempt canceled: %w", attemptCtx.Err())
			}

			return client, nil
		},
	)
	h.client = client
	if err != nil {
		// Log this as a test failure
		tc.FailFromError(err)
	}
	return nil
}

func (h *AbUpdateHelper) checkDiagnostics(tc storm.TestCase) error {
	if h.args.TridentRuntimeType == trident.RuntimeTypeNone {
		tc.Skip("No Trident environment specified")
	}

	if h.client == nil {
		var err error
		h.client, err = stormsshclient.OpenSshClient(h.args.SshCliSettings)
		if err != nil {
			return fmt.Errorf("failed to open SSH client: %w", err)
		}
	}
	defer h.client.Close()

	return stormdiagnostics.CheckDiagnostics(h.client, h.args.TridentRuntimeType, h.args.EnvVars)
}

func checkUrlIsAccessible(url string) error {
	resp, err := http.Head(url)
	if err != nil {
		return fmt.Errorf("failed to check new image URL: %w", err)
	}
	if resp.StatusCode != http.StatusOK {
		return fmt.Errorf("new image URL is not accessible: %s, got HTTP code: %d", url, resp.StatusCode)
	}

	return nil
}

// Update the paths of the extension images. This update happens only once, from
// version 1 to 2. If images are already version 2, then keep as is.
func updateExtensions(osConfig map[string]interface{}) error {
	for _, extensionType := range []string{"sysexts", "confexts"} {
		extensions, ok := osConfig[extensionType].([]interface{})
		if !ok || len(extensions) == 0 {
			continue // No extensions of this type, skip
		}
		extension, ok := extensions[0].(map[string]interface{})
		if !ok {
			continue // Invalid extension format, skip
		}

		// Update URL from version 1 to 2
		oldUrl, ok := extension["url"].(string)
		if !ok || !strings.HasSuffix(oldUrl, ".1") {
			continue // No URL or not version 1, skip
		}
		trimmedUrl := strings.TrimSuffix(oldUrl, ".1")
		newUrl := fmt.Sprintf("%s.2", trimmedUrl)

		// Update path from version 1 to 2
		oldPath, ok := extension["path"].(string)
		if !ok || !strings.HasSuffix(oldPath, "-1.raw") {
			continue
		}
		newPath := strings.TrimSuffix(oldPath, "-1.raw") + "-2.raw"

		// Calculate new hash
		newHash, err := pullImageAndCalculateSha384(newUrl)
		if err != nil {
			return fmt.Errorf("failed to calculate SHA384 hash of %s: %w", newUrl, err)
		}

		// Update the extension configuration
		extension["url"] = newUrl
		extension["sha384"] = newHash
		extension["path"] = newPath
	}

	return nil
}

// Download the new extension image and calculate SHA384 hash to populate the
// updated Host Configuration.
func pullImageAndCalculateSha384(imageUrl string) (string, error) {
	url := strings.TrimPrefix(imageUrl, "oci://")
	parts := strings.Split(url, ":")
	if len(parts) != 2 {
		return "", fmt.Errorf("invalid image URL format: %s", imageUrl)
	}
	ref := parts[0]
	tag := parts[1]

	// Create repository client
	repo, err := remote.NewRepository(ref)
	if err != nil {
		return "", fmt.Errorf("failed to create repository client: %w", err)
	}

	// Create temporary directory to pull files into
	tempDir, err := os.MkdirTemp("", "oras_pull_*")
	if err != nil {
		return "", fmt.Errorf("failed to create temp directory: %w", err)
	}
	defer os.RemoveAll(tempDir) // Clean up

	// Create file store targeting the temp directory
	fileStore, err := file.New(tempDir)
	if err != nil {
		return "", fmt.Errorf("failed to create file store: %w", err)
	}
	defer fileStore.Close()

	// Pull the artifact
	_, err = oras.Copy(context.Background(), repo, tag, fileStore, tag, oras.DefaultCopyOptions)
	if err != nil {
		return "", fmt.Errorf("failed to pull artifact: %w", err)
	}

	// Find the .raw file in the directory
	files, err := os.ReadDir(tempDir)
	if err != nil {
		return "", fmt.Errorf("failed to read temp directory: %w", err)
	}
	if len(files) != 1 {
		return "", fmt.Errorf("expected to find exactly one file in temp directory after pulling artifact")
	}
	rawFilePath := path.Join(tempDir, files[0].Name())

	// Hash the .raw file
	return stormsha384.CalculateSha384(rawFilePath)
}
