package e2e

import (
	"encoding/json"
	"fmt"
	"slices"
	"strings"
	"tridenttools/storm/e2e/scenario"
	"tridenttools/storm/e2e/testrings"
	"tridenttools/storm/utils"
	"tridenttools/storm/utils/trident"

	"github.com/microsoft/storm/pkg/storm/core"
)

type TridentE2EMatrixScriptSet struct {
	E2eScenarioMatrix TridentE2EScenarioMatrix `cmd:"" name:"e2e-matrix" help:"Generate a DevOps matrix for Trident E2E scenarios"`
}

// This script receives a test ring as input and generates Azure DevOps matrix
// variables for all combinations of hardware, runtime and distro. Each matrix
// variable will contain the list of all scenarios that must be run for this
// ring with its combination of settings.
type TridentE2EScenarioMatrix struct {
	TestRing   testrings.TestRing `arg:"" name:"test-ring" help:"The current test ring to consider when generating the matrix"`
	SecureBoot bool               `name:"secure-boot" help:"Enable encryption scenarios, which require Secure Boot." default:"true"`
}

func (s *TridentE2EScenarioMatrix) Run(suite core.SuiteContext) error {
	testRing, resolution := testrings.Resolve(s.TestRing)
	switch resolution {
	case testrings.ResolvedAlias:
		suite.Logger().Infof("Pipeline stage type '%s' maps to test ring '%s'",
			s.TestRing.ToString(), testRing.ToString())
	case testrings.ResolvedFallback:
		// Surface this in the pipeline UI: the alternative is an empty matrix
		// and a stage that reports success without running any scenario.
		utils.LogAzureDevopsWarning(fmt.Sprintf(
			"Unknown test ring '%s'; falling back to '%s'. Add it to pipelineStageAliases in testrings if it should map elsewhere.",
			s.TestRing.ToString(), testRing.ToString()))
		suite.Logger().Warnf("Unknown test ring '%s'; falling back to '%s'",
			s.TestRing.ToString(), testRing.ToString())
	}

	suite.Logger().Infof("Generating Trident E2E test matrices for test ring '%s'", testRing.ToString())

	configurations := make(map[string]string)
	for _, entry := range suite.Scenarios() {
		if execution, ok := entry.(*scenario.TridentE2EScenario); ok {
			configurations[execution.Name()] = execution.ConfigurationName()
		}
	}

	// Keep existing AZL3 variable names; AZL4 uses separate matrices.
	for _, distro := range []string{"azl3", "azl4"} {
		for _, hw := range scenario.HardwareTypes() {
			for _, rt := range trident.RuntimeTypes() {

				// Get all matching scenarios for this hardware/runtime/testring combination
				matchingScenarios := GetScenariosByHardwareAndRuntime(suite, hw, rt, testRing, distro, s.SecureBoot)
				slices.Sort(matchingScenarios)

				// Generate the matrix JSON
				matrixJson, err := s.GenerateMatrix(matchingScenarios, hw, rt, testRing, distro, configurations)
				if err != nil {
					return fmt.Errorf("failed to generate matrix for hardware '%s' and runtime '%s': %w", hw, rt, err)
				}

				// Set the Azure DevOps output variable name to contain the hardware and runtime types
				variable := fmt.Sprintf("TEST_MATRIX_E2E_%s_%s", strings.ToUpper(hw.ToString()), strings.ToUpper(rt.ToString()))
				if distro != "azl3" {
					variable += "_" + strings.ToUpper(distro)
				}

				// Set the output variable
				utils.SetAzureDevopsOutputVariable(variable, matrixJson)

				// Log summary
				scenarioNames := ""
				for _, name := range matchingScenarios {
					scenarioNames += fmt.Sprintf(" - %s\n", name)
				}
				suite.Logger().Infof("Generated matrix for hardware '%s', runtime '%s' and distro '%s' with %d scenarios:\n%s", hw, rt, distro, len(matchingScenarios), scenarioNames)
			}
		}
	}

	return nil
}

// GetScenariosByHardwareAndRuntime selects scenarios matching the hardware,
// runtime, distro and test ring, excluding encryption without Secure Boot.
func GetScenariosByHardwareAndRuntime(
	suite core.SuiteContext,
	hardware scenario.HardwareType,
	runtime trident.RuntimeType,
	testRing testrings.TestRing,
	distro string,
	secureBoot bool,
) []string {
	// Get all scenarios from the suite
	scenarios := suite.Scenarios()
	outputScenarios := []string{}
	for _, sc := range scenarios {
		// Only consider Trident E2E scenarios
		tridentScenario, ok := sc.(*scenario.TridentE2EScenario)
		if !ok {
			continue
		}

		// Check if the scenario is enabled for the given test ring
		if !tridentScenario.TestRings().Contains(testRing) {
			continue
		}

		// Check if the scenario matches the given hardware and runtime types
		if tridentScenario.HardwareType() != hardware || tridentScenario.RuntimeType() != runtime {
			continue
		}
		if tridentScenario.Distro() != distro {
			continue
		}

		if !secureBoot && tridentScenario.HasEncryption() {
			continue
		}

		// Add the scenario name to the output list
		outputScenarios = append(outputScenarios, tridentScenario.Name())
	}

	return outputScenarios
}

// Receives a list of scenario names and generates a JSON matrix containing
// those scenarios along with the provided hardware and runtime types.
//
// Example:
//
// ```json
//
//	{
//	  "scenario1": {
//	    "scenario": "scenario1",
//	    "hardware": "baremetal",
//	    "runtime": "kubernetes"
//	  },
//	  "scenario2": {
//	    "scenario": "scenario2",
//	    "hardware": "baremetal",
//	    "runtime": "kubernetes"
//	  }
//	}
//
// ```
//
// Note: the example is indented for readability; the actual output is not indented.
func (s *TridentE2EScenarioMatrix) GenerateMatrix(
	matchingScenarios []string,
	hardware scenario.HardwareType,
	runtime trident.RuntimeType,
	testRing testrings.TestRing,
	distro string,
	configurations map[string]string,
) (string, error) {
	output := make(outputMatrix)
	for _, scenarioName := range matchingScenarios {
		config, found := configurations[scenarioName]
		if !found || config == "" {
			return "", fmt.Errorf("scenario %q has no canonical configuration", scenarioName)
		}
		installer, err := installerIsoName(config, runtime, distro)
		if err != nil {
			return "", err
		}

		output[scenarioName] = matrixEntry{
			Scenario: scenarioName,
			Hardware: hardware.ToString(),
			Runtime:  runtime.ToString(),
			TestRing: testRing.ToString(),
			Distro:   distro,

			// Facts the pipeline needs about the scenario. They are derived
			// here, where the scenario name is composed, rather than being
			// parsed back out of it with sed in a pipeline step.
			ConfigurationName:     config,
			RuntimeEnvironment:    runtime.ToString(),
			DeploymentEnvironment: hardware.DeploymentEnvironment(),
			InstallerIsoName:      installer,
		}
	}

	rawJson, err := json.Marshal(output)
	if err != nil {
		return "", fmt.Errorf("failed to marshal matrix to JSON: %w", err)
	}

	return string(rawJson), nil
}

type outputMatrix map[string]matrixEntry

type matrixEntry struct {
	Scenario string `json:"SCENARIO"`
	Hardware string `json:"HARDWARE"`
	Runtime  string `json:"RUNTIME"`
	TestRing string `json:"TEST_RING"`
	Distro   string `json:"DISTRO"`

	// Emitted under the names the E2E test execution template consumes.
	ConfigurationName     string `json:"tridentConfigurationName"`
	RuntimeEnvironment    string `json:"tridentRuntimeEnv"`
	DeploymentEnvironment string `json:"tridentDeploymentEnv"`
	InstallerIsoName      string `json:"installerISOName"`
}

func installerIsoName(config string, runtime trident.RuntimeType, distro string) (string, error) {
	name := "trident-installer"
	switch {
	case config == "split":
		if runtime != trident.RuntimeTypeHost {
			return "", fmt.Errorf("split installers support host runtime only")
		}
		name = "trident-split-installer"
	case runtime == trident.RuntimeTypeContainer:
		name = "trident-container-installer"
	case runtime != trident.RuntimeTypeHost:
		return "", fmt.Errorf("unsupported installer runtime %q", runtime)
	}
	switch distro {
	case "azl3":
		return name, nil
	case "azl4":
		if config == "split" {
			return "trident-split-installer-azl4", nil
		}
		if runtime == trident.RuntimeTypeContainer {
			return "trident-container-azl4-installer", nil
		}
		return "trident-azl4-installer", nil
	default:
		return "", fmt.Errorf("unsupported installer distro %q", distro)
	}
}
