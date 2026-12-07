package scenario

import (
	"testing"

	"tridenttools/pkg/hostconfig"
	"tridenttools/storm/e2e/testrings"
	"tridenttools/storm/utils/trident"
)

func TestSharedHostConfigurationExecutionsAreIndependent(t *testing.T) {
	input, err := hostconfig.NewHostConfigFromYaml([]byte("os: {hostname: original}"))
	if err != nil {
		t.Fatal(err)
	}
	build := func(distro string) *TridentE2EScenario {
		value, err := NewTridentE2EScenario(
			"root-verity-"+distro+"_vm-host", nil, input,
			TridentE2EHostConfigParams{Configuration: "root-verity", Distro: distro},
			HardwareTypeVM, trident.RuntimeTypeHost, testrings.TestRingSet{testrings.TestRingPrE2e})
		if err != nil {
			t.Fatal(err)
		}
		return value
	}
	three, four := build("azl3"), build("azl4")
	if _, err := three.config.Set("working-change", "os", "hostname"); err != nil {
		t.Fatal(err)
	}
	if _, err := three.originalConfig.Set("snapshot-change", "os", "hostname"); err != nil {
		t.Fatal(err)
	}
	for _, value := range []hostconfig.HostConfig{four.config, four.originalConfig, input} {
		if value.S("os", "hostname").Data() != "original" {
			t.Fatal("mutable state leaked between shared-configuration executions")
		}
	}
}

func TestCanonicalRerunPreservesFallbackExclusion(t *testing.T) {
	execution := newScenarioForTest(t, abConfig)
	execution.name = "rerun-azl4_vm-host"
	execution.configParams.Configuration = "rerun"
	if err := execution.injectUefiFallbackValidation(); err != nil {
		t.Fatal(err)
	}
	if execution.config.Exists("os", "uefiFallback") || execution.config.Exists("health", "checks") {
		t.Fatal("canonical rerun exclusion was lost behind a distro-qualified name")
	}
}
