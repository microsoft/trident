package e2e

import (
	"encoding/json"
	"testing"

	"tridenttools/storm/e2e/scenario"
	"tridenttools/storm/e2e/testrings"
	"tridenttools/storm/utils/trident"
)

func TestInstallerMatrixDistroRouting(t *testing.T) {
	for _, tc := range []struct {
		config, distro, want string
		runtime              trident.RuntimeType
	}{
		{"base", "azl3", "trident-installer", trident.RuntimeTypeHost},
		{"split", "azl3", "trident-split-installer", trident.RuntimeTypeHost},
		{"base", "azl3", "trident-container-installer", trident.RuntimeTypeContainer},
		{"base-azl4", "azl4", "trident-azl4-installer", trident.RuntimeTypeHost},
		{"split-azl4", "azl4", "trident-split-installer-azl4", trident.RuntimeTypeHost},
		{"base-azl4", "azl4", "trident-container-azl4-installer", trident.RuntimeTypeContainer},
	} {
		t.Run(tc.want, func(t *testing.T) {
			name := tc.config + "_vm-" + tc.runtime.ToString()
			canonical := tc.config
			if tc.distro == "azl4" {
				canonical = map[string]string{"base-azl4": "base", "split-azl4": "split"}[tc.config]
			}
			raw, err := (&TridentE2EScenarioMatrix{}).GenerateMatrix(
				[]string{name}, scenario.HardwareTypeVM, tc.runtime, testrings.TestRingPrE2e, tc.distro, map[string]string{name: canonical})
			if err != nil {
				t.Fatal(err)
			}
			var matrix outputMatrix
			if err := json.Unmarshal([]byte(raw), &matrix); err != nil {
				t.Fatal(err)
			}
			if matrix[name].InstallerIsoName != tc.want {
				t.Fatalf("wrong installer routing: %+v", matrix[name])
			}
		})
	}
}

func TestInstallerMatrixRejectsUnsupportedSelection(t *testing.T) {
	for _, tc := range []struct{ name, distro string }{
		{"split-azl4_vm-container", "azl4"},
		{"split_vm-container", "azl3"},
		{"base_vm-host", "unknown"},
	} {
		runtime := trident.RuntimeTypeHost
		if tc.distro != "unknown" {
			runtime = trident.RuntimeTypeContainer
		}
		canonical := "split"
		if tc.distro == "unknown" {
			canonical = "base"
		}
		if _, err := (&TridentE2EScenarioMatrix{}).GenerateMatrix(
			[]string{tc.name}, scenario.HardwareTypeVM, runtime, testrings.TestRingPrE2e, tc.distro, map[string]string{tc.name: canonical}); err == nil {
			t.Fatalf("unsupported selection accepted: %+v", tc)
		}
	}
}
