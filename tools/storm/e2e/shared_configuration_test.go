package e2e

import (
	"encoding/json"
	"testing"

	"tridenttools/storm/e2e/scenario"
	"tridenttools/storm/e2e/testrings"
	"tridenttools/storm/utils/trident"

	"github.com/sirupsen/logrus"
)

func TestSharedConfigurationDiscoveryAndExplicitMatrixIdentity(t *testing.T) {
	discovered, err := DiscoverTridentScenarios(logrus.New())
	if err != nil {
		t.Fatal(err)
	}
	found := 0
	for _, execution := range discovered {
		if execution.Name() == "root-verity-azl4_vm-host" ||
			execution.Name() == "root-verity-azl4_vm-container" {
			found++
			if execution.ConfigurationName() != "root-verity" || execution.Distro() != "azl4" {
				t.Fatalf("wrong shared identity: %s %s", execution.ConfigurationName(), execution.Distro())
			}
		}
	}
	if found != 2 {
		t.Fatalf("expected both shared AZL4 root executions, got %d", found)
	}
	name := "unrelated-execution_vm-host"
	raw, err := (&TridentE2EScenarioMatrix{}).GenerateMatrix(
		[]string{name}, scenario.HardwareTypeVM, trident.RuntimeTypeHost,
		testrings.TestRingPrE2e, "azl4", map[string]string{name: "root-verity"})
	if err != nil {
		t.Fatal(err)
	}
	var matrix outputMatrix
	if err := json.Unmarshal([]byte(raw), &matrix); err != nil {
		t.Fatal(err)
	}
	if matrix[name].ConfigurationName != "root-verity" ||
		matrix[name].InstallerIsoName != "trident-azl4-installer" {
		t.Fatalf("matrix inferred identity from execution name: %+v", matrix[name])
	}
	if _, err := (&TridentE2EScenarioMatrix{}).GenerateMatrix(
		[]string{name}, scenario.HardwareTypeVM, trident.RuntimeTypeHost,
		testrings.TestRingPrE2e, "azl4", nil); err == nil {
		t.Fatal("missing explicit configuration was accepted")
	}
}
