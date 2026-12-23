package scenario

import (
	"context"
	"fmt"
	"time"
	"tridenttools/pkg/hostconfig"
	"tridenttools/storm/e2e/testrings"
	"tridenttools/storm/utils/sshutils"
	"tridenttools/storm/utils/sysinspect"
	"tridenttools/storm/utils/trident"

	"github.com/microsoft/storm"
	"github.com/sirupsen/logrus"
	"golang.org/x/crypto/ssh"
)

const (
	defaultNetlaunchListenPort = 4000

	// How long to wait for the host to come back after a reboot it was told to
	// perform. This was 5 minutes, which proved too tight: with up to nineteen
	// VMs servicing concurrently on shared hosts, boots were still in progress
	// when the wait expired. A failure screenshot from build 1203168 caught one
	// mid-initrd, roughly three seconds into the kernel, at the moment the test
	// gave up on it.
	//
	// The cost of being generous is a slower failure when a host genuinely
	// never returns; the cost of being tight is a red run for a healthy host.
	postRebootReconnectTimeout = time.Minute * 10
)

type TridentE2EHostConfigParams struct {
	// Canonical source directory; empty preserves legacy name-based callers.
	Configuration string `yaml:"configuration"`

	// Empty preserves AZL3 for existing configurations.
	Distro string `yaml:"distro"`

	// Nil preserves Secure Boot for existing configurations.
	SecureBoot *bool `yaml:"secureBoot"`

	// Maximum expected failures for this scenario
	MaxExpectedFailures uint `yaml:"maxExpectedFailures"`

	// Ignore Trident Phonehome failures
	IgnorePhonehomeFailures bool `yaml:"ignorePhonehomeFailures"`

	// Whether this configuration uses a UKI-based image.
	IsUki bool `yaml:"isUki"`
}

type TridentE2EScenario struct {
	// Base scenario from the Storm framework to fulfill the interface.
	storm.BaseScenario

	// Configuration variables. All these fields are guaranteed to be set by the
	// constructor.

	// Name of the scenario
	name string
	// Tags associated with the scenario
	tags []string
	// Hardware type of the scenario
	hardware HardwareType
	// Runtime type of the scenario
	runtime trident.RuntimeType
	// Test rings that this scenario should be run in
	testRings testrings.TestRingSet
	// Original Host Configuration for this scenario, must NOT be modified
	// directly. Use `config` instead.
	originalConfig hostconfig.HostConfig
	// Parameters specific to this host configuration
	configParams TridentE2EHostConfigParams

	// Storm scenario arguments, populated when the scenario is executed.
	args struct {
		IsoPath               string             `name:"iso" help:"Path to the ISO to use for OS installation." required:"true"`
		PipelineRun           bool               `name:"pipeline-run" help:"Indicates whether the scenario is being run in a pipeline context. This will, among other things, install dependencies."`
		SecureBoot            bool               `name:"secure-boot" help:"Enable Secure Boot for the test VM and OS installation." default:"true"`
		TestImageDir          string             `short:"i" name:"test-image-dir" help:"Directory containing the test images to use for OS installation." default:"./artifacts/test-image"`
		LogstreamFile         string             `name:"logstream-file" help:"File to write logstream to." default:"logstream-full.log"`
		TracestreamFile       string             `name:"tracestream-file" help:"File to write tracestream to."`
		CertFile              string             `name:"signing-cert" help:"Path to certificate file to inject into VM EFI variables."`
		DumpSshKeyFile        string             `name:"dump-ssh-key" help:"If set, the SSH private key used for VM access will be dumped to the specified file."`
		VmWaitForLoginTimeout int                `name:"vm-wait-for-login-timeout" help:"Time in seconds to wait for the VM to reach login prompt." default:"600"`
		TestRing              testrings.TestRing `name:"test-ring" help:"The test ring in which this scenario is being executed. Defaults to lowest ring for this scenario." env:"TEST_RING"`
		SysextOciUrl          string             `name:"sysext-oci-url" help:"OCI URL of a system extension image to inject into the Host Configuration (os.sysexts)."`
		SysextSha384          string             `name:"sysext-sha384" help:"SHA384 of the system extension image referenced by --sysext-oci-url."`
		// Components of the pushed sysext image. Given these, the scenario
		// assembles the OCI URL and hashes the local image itself, so the
		// caller does not have to build either. Empty values mean "no sysext",
		// which is how a configuration that does not use extensions passes
		// through without the caller needing a conditional.
		SysextAcr        string `name:"sysext-acr" help:"ACR name hosting the pushed system extension image."`
		SysextRepo       string `name:"sysext-repo" help:"ACR repository holding the pushed system extension image."`
		SysextTag        string `name:"sysext-tag" help:"Tag of the pushed system extension image."`
		SysextFile       string `name:"sysext-file" help:"Local path of the system extension image, hashed to verify the pushed copy."`
		ConfextOciUrl    string `name:"confext-oci-url" help:"OCI URL of a configuration extension image to inject into the Host Configuration (os.confexts)."`
		ConfextSha384    string `name:"confext-sha384" help:"SHA384 of the configuration extension image referenced by --confext-oci-url."`
		OciImageUrl      string `name:"oci-image-url" help:"If set, overwrites the Host Configuration image.url with this OCI URL (ACR-hosted COSI)."`
		UefiFallbackMode string `name:"uefi-fallback-mode" help:"UEFI fallback mode to validate (disabled, conservative, optimistic). Defaults to one derived from the configuration name." enum:"disabled,conservative,optimistic," default:""`
	}

	// Runtime variables

	// Stores the SSH private key for VM access
	sshPrivateKey []byte

	// Stores information about the test host once it has been set up
	testHost testHostInfo

	// Set when the running case ends as a skip, so withFailureScreenshot can
	// tell a skip apart from a failure (both unwind via runtime.Goexit).
	caseSkipped bool

	// Stores an open ssh.Client to the test host
	sshClient *ssh.Client

	// Version of the image, used for AB update tests
	version uint

	// Expected active A/B volume after the most recent servicing operation.
	// Initialized to volume-a on clean install and flipped after each
	// successful A/B update. Read by validation cases.
	expectedActiveVolume trident.AbVolumeSelection

	// Working copy of the host configuration, modified during test execution to
	// reflect changes such as AB updates.
	config hostconfig.HostConfig

	// Prepared install HC; never modified by servicing or validators.
	validationConfig hostconfig.HostConfig
}

func NewTridentE2EScenario(
	name string,
	tags []string,
	config hostconfig.HostConfig,
	configParams TridentE2EHostConfigParams,
	hardware HardwareType,
	runtime trident.RuntimeType,
	testRings testrings.TestRingSet,
) (*TridentE2EScenario, error) {
	if configParams.Distro == "" {
		configParams.Distro = "azl3"
	}
	if configParams.Distro != "azl3" && configParams.Distro != "azl4" {
		return nil, fmt.Errorf("unsupported E2E distro %q", configParams.Distro)
	}
	if configParams.Distro == "azl4" &&
		((hardware != HardwareTypeVM && hardware != HardwareTypeBM) || (runtime != trident.RuntimeTypeHost && runtime != trident.RuntimeTypeContainer)) {
		return nil, fmt.Errorf("AZL4 E2E supports VM/baremetal host/container scenarios only")
	}
	originalClone, err := config.Clone()
	if err != nil {
		return nil, fmt.Errorf("failed to clone original Host Configuration: %w", err)
	}
	configClone, err := config.Clone()
	if err != nil {
		return nil, fmt.Errorf("failed to clone Host Configuration: %w", err)
	}

	return &TridentE2EScenario{
		name:           name,
		tags:           tags,
		originalConfig: originalClone,
		configParams:   configParams,
		hardware:       hardware,
		runtime:        runtime,
		testRings:      testRings,
		config:         configClone,
	}, nil
}

func (s *TridentE2EScenario) Args() any {
	return &s.args
}

func (s *TridentE2EScenario) Setup(storm.SetupCleanupContext) error {
	// A clean install boots the A volume; A/B updates flip this.
	s.expectedActiveVolume = trident.AbVolumeA

	if s.args.TestRing == testrings.TestRingEmpty {
		// Default to lowest ring
		lowestRing, err := s.testRings.Lowest()
		if err != nil {
			return fmt.Errorf("failed to determine lowest test ring: %w", err)
		}

		s.args.TestRing = lowestRing
	}

	return nil
}

func (s *TridentE2EScenario) Cleanup(storm.SetupCleanupContext) error {
	if s.sshClient != nil {
		s.sshClient.Close()
		s.sshClient = nil
	}

	if s.testHost != nil {
		err := s.testHost.Cleanup()
		if err != nil {
			return fmt.Errorf("failed to clean up test host: %w", err)
		}
	}

	return nil
}

func (s *TridentE2EScenario) TestRings() testrings.TestRingSet {
	return s.testRings
}

func (s *TridentE2EScenario) Name() string {
	return s.name
}

func (s *TridentE2EScenario) Tags() []string {
	return s.tags
}

func (s *TridentE2EScenario) HardwareType() HardwareType {
	return s.hardware
}

func (s *TridentE2EScenario) RuntimeType() trident.RuntimeType {
	return s.runtime
}

func (s *TridentE2EScenario) HasEncryption() bool {
	return s.originalConfig.HasEncryption()
}

func (s *TridentE2EScenario) ConfigurationName() string {
	return s.configName()
}

func (s *TridentE2EScenario) Distro() string {
	return s.configParams.Distro
}

func (s *TridentE2EScenario) secureBootEnabled() bool {
	return s.args.SecureBoot && (s.configParams.SecureBoot == nil || *s.configParams.SecureBoot)
}

func (s *TridentE2EScenario) RegisterTestCases(r storm.TestRegistrar) error {
	if s.hardware.IsVM() {
		r.RegisterTestCase("install-vm-deps", s.installVmDependencies)
	}

	r.RegisterTestCase("prepare-hc", s.prepareHostConfig)
	// Ensure the versioned test images the A/B updates will request exist
	// (folds the versioning half of the legacy prepare-images helper). No-op
	// for non-A/B and OCI-hosted images.
	r.RegisterTestCase("prepare-test-images", s.prepareTestImages)
	r.RegisterTestCase("setup-test-host", s.setupTestHost)
	r.RegisterTestCase("install-os", s.withFailureScreenshot(s.installOs))
	r.RegisterTestCase("check-trident-ssh", s.withFailureScreenshot(s.checkTridentViaSshAfterInstall))
	r.RegisterTestCase("validate-install", s.validateHostState)
	// Host-only SELinux + tracing diagnostics, scoped to the clean install
	// (mirrors legacy check-selinux/check-tracing). Self-skips on container.
	r.RegisterTestCase("validate-host-diagnostics", s.validateHostDiagnostics)
	r.RegisterTestCase("collect-container-logs", s.collectContainerLogs)
	// Parity with legacy's "Capture screenshot: clean install". Registered as
	// its own case so the capture is visible in the report; it never fails.
	r.RegisterTestCase("capture-install-screenshot", func(tc storm.TestCase) error {
		s.captureScreenshot(tc, installScreenshotArtifact)
		return nil
	})
	// Boot timings for the clean install, appended to the install's own
	// trace-stream file (folds the pipeline's post-install boot-metrics helper
	// invocation). Registered after the validations so this telemetry-only case
	// can never pre-empt them.
	r.RegisterTestCase("collect-install-boot-metrics", s.collectInstallBootMetrics)

	if s.originalConfig.HasABUpdate() {
		s.addAbUpdateTests(r, "ab-update-1")
		r.RegisterTestCase("validate-ab-update-1", s.validateHostState)
		// Boot timings for the first A/B update. Legacy measured only this one
		// update, so the later servicing phases below are left unmeasured.
		// Registered after the validation for the same reason as the install.
		r.RegisterTestCase("collect-ab-update-boot-metrics",
			s.collectAbUpdateBootMetrics("ab-update-1-ab-update"))
		// Auto-rollback: force a failing A/B update and confirm the host rolls
		// back to the current volume. Legacy runs this for every A/B config.
		s.addAutoRollbackTests(r)
		// Second A/B update: the return update into OS A after the rollback.
		s.addSecondAbUpdateTests(r)
		s.addSplitABUpdateTests(r, "ab-update-split")
		// Validation of the split A/B update must skip on the same rings its
		// update cases do, otherwise it would run (and likely fail) against a
		// host that never underwent the split update.
		r.RegisterTestCase("validate-ab-update-split", func(tc storm.TestCase) error {
			s.skipIfSplitTestsDisabled(tc)
			return s.validateHostState(tc)
		})

		// Manual rollback: after the A/B updates, explicitly roll back to the
		// previously-committed volume and validate. Legacy runs this VM-only.
		if s.hardware.IsVM() {
			s.addManualRollbackTests(r)
		}
	}

	// Rebuild-raid self-selects independently of A/B: any config with software
	// RAID that is not usr-verity. Legacy runs it VM-only (BM not yet ported).
	if s.hardware.IsVM() && s.originalConfig.HasRebuildableRaid() {
		s.addRebuildRaidTests(r)
	}
	return nil
}

// populateSshClient ensures that `s.sshClient` is populated with a valid SSH client
// connected to the test host. If there is already an open client, it checks if
// it's still valid; if not, it opens a new client.
//
// ctx bounds only the dial/redial loop, never the returned client. Callers pass
// tc.Context(), which storm cancels when the test case ends, while s.sshClient
// deliberately outlives the case that opened it. That is safe today because
// CreateSshClientWithRedial uses ctx solely for the retry loop and hands back a
// *ssh.Client that is not tied to it. Do not thread ctx into the client's own
// operations: doing so would bind a cross-case resource to a context that is
// already cancelled by the time the next case uses it.
func (s *TridentE2EScenario) populateSshClient(ctx context.Context) error {
	if s.sshClient != nil {
		logrus.Debug("SSH client already exists, checking validity")
		// There is already an open client, check if it's still valid.
		session, err := s.sshClient.NewSession()
		if err == nil {
			// Session creation succeeded, so the client is still valid. We
			// ignore any error from closing the short-lived session here, as it
			// does not affect the validity of the client itself.
			_ = session.Close()
			logrus.Debug("SSH client is still valid")
			return nil
		}

		// Not valid anymore, close it.
		logrus.Debug("SSH client is no longer valid, reopening")
		s.sshClient.Close()
		s.sshClient = nil
	}

	// If we got here we need to open a new client.

	config := sshutils.SshClientConfig{
		Host:       s.testHost.IPAddress().String(),
		Port:       22,
		User:       testingUsername,
		PrivateKey: s.sshPrivateKey,
		Timeout:    time.Duration(3) * time.Minute,
	}

	logrus.Infof("Creating SSH client to test host at %s", config.FullHost())
	client, err := sshutils.CreateSshClientWithRedial(ctx, time.Second, config)
	if err != nil {
		return fmt.Errorf("failed to create SSH client to test host: %w", err)
	}

	s.sshClient = client

	// For the container runtime, prepare the freshly-connected host the same way
	// the pytest suite did at connection time: disable SELinux enforcement and
	// load the Trident container image into Docker. This runs on every new
	// connection (initial and post-reboot reconnects) because setenforce does
	// not persist across reboots.
	if s.runtime == trident.RuntimeTypeContainer {
		if err := s.prepareContainerRuntime(); err != nil {
			return fmt.Errorf("failed to prepare container runtime: %w", err)
		}
	}

	return nil
}

// prepareContainerRuntime readies a container-runtime host for Trident commands:
// it disables SELinux enforcement (the container runtime requires permissive
// mode) and loads the Trident container image into Docker. Mirrors the container
// handling in the pytest suite's connection fixture.
func (s *TridentE2EScenario) prepareContainerRuntime() error {
	mode, err := sysinspect.Getenforce(s.sshClient)
	if err != nil {
		return fmt.Errorf("failed to query SELinux mode: %w", err)
	}
	if mode != "Disabled" {
		if err := sysinspect.Setenforce(s.sshClient, false); err != nil {
			return fmt.Errorf("failed to set SELinux permissive: %w", err)
		}
	}

	if err := trident.LoadTridentContainer(s.sshClient); err != nil {
		return fmt.Errorf("failed to load Trident container image: %w", err)
	}

	return nil
}
