package e2e

import (
	"encoding/json"
	"slices"
	"strings"
	"testing"

	"tridenttools/storm/e2e/scenario"
	"tridenttools/storm/e2e/testrings"
	"tridenttools/storm/utils/trident"

	"github.com/microsoft/storm/pkg/storm/core"
	"github.com/sirupsen/logrus"
)

func TestAzl4ScenarioCoverageMatchesAzl3(t *testing.T) {
	scenarios, err := DiscoverTridentScenarios(logrus.New())
	if err != nil {
		t.Fatal(err)
	}
	byDistro := map[string]map[string]*scenario.TridentE2EScenario{
		"azl3": {},
		"azl4": {},
	}
	for i := range scenarios {
		s := &scenarios[i]
		entries, ok := byDistro[s.Distro()]
		if !ok {
			t.Fatalf("unexpected distro %q", s.Distro())
		}
		key := s.ConfigurationName() + "_" + s.HardwareType().ToString() + "-" + s.RuntimeType().ToString()
		if entries[key] != nil {
			t.Fatalf("duplicate %s execution for %s", s.Distro(), key)
		}
		entries[key] = s
	}
	if len(byDistro["azl3"]) == 0 || len(byDistro["azl3"]) != len(byDistro["azl4"]) {
		t.Fatalf("distro coverage differs: AZL3=%d AZL4=%d", len(byDistro["azl3"]), len(byDistro["azl4"]))
	}
	for key, baseline := range byDistro["azl3"] {
		native4 := byDistro["azl4"][key]
		if native4 == nil {
			t.Fatalf("missing AZL4 execution for %s", key)
		}
		expectedName := strings.Replace(baseline.Name(), "_", "-azl4_", 1)
		if native4.Name() != expectedName {
			t.Errorf("AZL4 execution %q should be named %q", native4.Name(), expectedName)
		}
		for _, ring := range []testrings.TestRing{
			testrings.TestRingPrE2e, testrings.TestRingCi,
			testrings.TestRingPre, testrings.TestRingFullValidation,
		} {
			if native4.TestRings().Contains(ring) != baseline.TestRings().Contains(ring) {
				t.Errorf("ring %s differs for %s", ring, key)
			}
		}
	}
}

func TestAzl4MatrixCarriesDistroAndHostInstaller(t *testing.T) {
	matrix, err := (&TridentE2EScenarioMatrix{}).GenerateMatrix(
		[]string{"base-azl4_vm-host"}, scenario.HardwareTypeVM,
		trident.RuntimeTypeHost, testrings.TestRingPrE2e, "azl4",
		map[string]string{"base-azl4_vm-host": "base"},
	)
	if err != nil {
		t.Fatal(err)
	}
	var parsed outputMatrix
	if err := json.Unmarshal([]byte(matrix), &parsed); err != nil {
		t.Fatal(err)
	}
	entry := parsed["base-azl4_vm-host"]
	if entry.Distro != "azl4" || entry.ConfigurationName != "base" ||
		entry.InstallerIsoName != "trident-azl4-installer" ||
		entry.RuntimeEnvironment != "host" {
		t.Fatalf("incorrect AZL4 matrix routing: %+v", entry)
	}
}

type matrixTestSuite struct {
	core.SuiteContext
	scenarios []core.Scenario
}

func (s matrixTestSuite) Scenarios() []core.Scenario { return s.scenarios }

func TestMatrixSelectionDoesNotMixDistros(t *testing.T) {
	discovered, err := DiscoverTridentScenarios(logrus.New())
	if err != nil {
		t.Fatal(err)
	}
	suite := matrixTestSuite{}
	for i := range discovered {
		suite.scenarios = append(suite.scenarios, &discovered[i])
	}
	for _, runtime := range []trident.RuntimeType{trident.RuntimeTypeHost, trident.RuntimeTypeContainer} {
		azl3 := GetScenariosByHardwareAndRuntime(suite, scenario.HardwareTypeVM,
			runtime, testrings.TestRingPrE2e, "azl3")
		azl4 := GetScenariosByHardwareAndRuntime(suite, scenario.HardwareTypeVM,
			runtime, testrings.TestRingPrE2e, "azl4")
		if len(azl3) == 0 {
			t.Fatalf("no baseline scenarios for runtime %s", runtime)
		}
		expected := make([]string, 0, len(azl3))
		for _, name := range azl3 {
			if strings.Contains(name, "-azl4_") {
				t.Fatalf("AZL4 scenario in AZL3 matrix: %s", name)
			}
			expected = append(expected, strings.Replace(name, "_", "-azl4_", 1))
		}
		slices.Sort(expected)
		slices.Sort(azl4)
		if !slices.Equal(azl4, expected) {
			t.Fatalf("runtime %s: AZL4=%v, expected=%v", runtime, azl4, expected)
		}
	}
}
