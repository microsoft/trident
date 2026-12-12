package e2e

import (
	"fmt"
	"slices"
	"testing"
	"tridenttools/pkg/hostconfig"
	"tridenttools/storm/e2e/scenario"
	"tridenttools/storm/e2e/testrings"
	"tridenttools/storm/utils/trident"

	"github.com/alecthomas/kong"
	"github.com/microsoft/storm/pkg/storm/core"
)

type matrixTestSuite struct {
	core.SuiteContext
	scenarios []core.Scenario
}

func (s matrixTestSuite) Scenarios() []core.Scenario { return s.scenarios }

func TestMatrixSecureBootOptions(t *testing.T) {
	for _, tc := range []struct {
		name  string
		flags []string
		want  bool
	}{
		{"default enabled", nil, true},
		{"dev disabled", []string{"--secure-boot=False"}, false},
		{"prod enabled", []string{"--secure-boot=True"}, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var matrix TridentE2EScenarioMatrix
			parser, err := kong.New(&matrix)
			if err != nil {
				t.Fatal(err)
			}
			if _, err := parser.Parse(append([]string{"azl-validation"}, tc.flags...)); err != nil {
				t.Fatal(err)
			}
			if matrix.SecureBoot != tc.want {
				t.Fatalf("SecureBoot = %t, want %t", matrix.SecureBoot, tc.want)
			}
		})
	}
}

func TestMatrixExcludesEncryptionWithoutSecureBoot(t *testing.T) {
	var suite matrixTestSuite
	for _, distro := range []string{"azl3", "azl4"} {
		for _, rt := range trident.RuntimeTypes() {
			for _, name := range []string{"base", "encrypted-swap", "combined"} {
				config := map[string]any{"storage": map[string]any{}}
				if name != "base" {
					config["storage"] = map[string]any{
						"encryption": map[string]any{"volumes": []any{map[string]any{"id": "encrypted"}}},
					}
				}
				sc, err := scenario.NewTridentE2EScenario(
					scenario.ScenarioName(name+"-"+distro, scenario.HardwareTypeVM, rt), nil,
					hostconfig.NewHostConfigFromInterface(config), scenario.TridentE2EHostConfigParams{Distro: distro},
					scenario.HardwareTypeVM, rt, testrings.TestRingSet{testrings.TestRingFullValidation},
				)
				if err != nil {
					t.Fatal(err)
				}
				suite.scenarios = append(suite.scenarios, sc)
			}
		}
	}

	for _, distro := range []string{"azl3", "azl4"} {
		for _, rt := range trident.RuntimeTypes() {
			for _, secureBoot := range []bool{false, true} {
				t.Run(fmt.Sprintf("%s/%s/secure-boot=%t", distro, rt, secureBoot), func(t *testing.T) {
					want := []string{scenario.ScenarioName("base-"+distro, scenario.HardwareTypeVM, rt)}
					if secureBoot {
						for _, name := range []string{"encrypted-swap", "combined"} {
							want = append(want, scenario.ScenarioName(name+"-"+distro, scenario.HardwareTypeVM, rt))
						}
					}
					got := GetScenariosByHardwareAndRuntime(suite, scenario.HardwareTypeVM, rt, testrings.TestRingFullValidation, distro, secureBoot)
					slices.Sort(got)
					slices.Sort(want)
					if !slices.Equal(got, want) {
						t.Fatalf("matrix scenarios = %v, want %v", got, want)
					}
				})
			}
		}
	}
}
