package e2e

import (
	"encoding/json"
	"fmt"
	"os"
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
// variables for all combinations of hardware and runtime types. Each matrix
// variable will contain the list of all scenarios that must be run for this
// ring with its combination of settings.
type TridentE2EScenarioMatrix struct {
	TestRing    testrings.TestRing `arg:"" name:"test-ring" help:"The current test ring to consider when generating the matrix"`
	CatalogFile string             `name:"catalog-file" help:"Write an exclusive JSON catalog of selected VM scenarios and registered cases instead of Azure DevOps variables."`
}

func (s *TridentE2EScenarioMatrix) Run(suite core.SuiteContext) error {
	testRing, resolution := testrings.Resolve(s.TestRing)
	switch resolution {
	case testrings.ResolvedAlias:
		suite.Logger().Infof("Pipeline stage type '%s' maps to test ring '%s'",
			s.TestRing.ToString(), testRing.ToString())
	case testrings.ResolvedFallback:
		if s.CatalogFile != "" {
			return fmt.Errorf("unknown test ring %q for VM catalog", s.TestRing.ToString())
		}
		// Surface this in the pipeline UI: the alternative is an empty matrix
		// and a stage that reports success without running any scenario.
		utils.LogAzureDevopsWarning(fmt.Sprintf(
			"Unknown test ring '%s'; falling back to '%s'. Add it to pipelineStageAliases in testrings if it should map elsewhere.",
			s.TestRing.ToString(), testRing.ToString()))
		suite.Logger().Warnf("Unknown test ring '%s'; falling back to '%s'",
			s.TestRing.ToString(), testRing.ToString())
	}

	if s.CatalogFile != "" {
		catalog, err := vmCatalog(suite.Scenarios(), testRing)
		if err != nil {
			return err
		}
		content, err := json.MarshalIndent(catalog, "", "  ")
		if err != nil {
			return fmt.Errorf("failed to marshal VM catalog: %w", err)
		}
		file, err := os.OpenFile(s.CatalogFile, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0o644)
		if err != nil {
			return fmt.Errorf("failed to create VM catalog %q: %w", s.CatalogFile, err)
		}
		_, writeErr := file.Write(append(content, '\n'))
		closeErr := file.Close()
		if writeErr != nil {
			return fmt.Errorf("failed to write VM catalog %q: %w", s.CatalogFile, writeErr)
		}
		if closeErr != nil {
			return fmt.Errorf("failed to close VM catalog %q: %w", s.CatalogFile, closeErr)
		}
		return nil
	}

	suite.Logger().Infof("Generating Trident E2E test matrices for test ring '%s'", testRing.ToString())

	// Iterate over all hardware and runtime types to generate the corresponding matrices
	for _, hw := range scenario.HardwareTypes() {
		for _, rt := range trident.RuntimeTypes() {

			// Get all matching scenarios for this hardware/runtime/testring combination
			matchingScenarios := GetScenariosByHardwareAndRuntime(suite, hw, rt, testRing)
			slices.Sort(matchingScenarios)

			// Generate the matrix JSON
			matrixJson, err := s.GenerateMatrix(matchingScenarios, hw, rt, testRing)
			if err != nil {
				return fmt.Errorf("failed to generate matrix for hardware '%s' and runtime '%s': %w", hw, rt, err)
			}

			// Set the Azure DevOps output variable name to contain the hardware and runtime types
			variable := fmt.Sprintf("TEST_MATRIX_E2E_%s_%s", strings.ToUpper(hw.ToString()), strings.ToUpper(rt.ToString()))

			// Set the output variable
			utils.SetAzureDevopsOutputVariable(variable, matrixJson)

			// Log summary
			scenarioNames := ""
			for _, name := range matchingScenarios {
				scenarioNames += fmt.Sprintf(" - %s\n", name)
			}
			suite.Logger().Infof("Generated matrix for hardware '%s' and runtime '%s' with %d scenarios:\n%s", hw, rt, len(matchingScenarios), scenarioNames)
		}
	}

	return nil
}

type vmProfileCatalog struct {
	SchemaVersion int                 `json:"schemaVersion"`
	TestRing      string              `json:"testRing"`
	Scenarios     []vmProfileScenario `json:"scenarios"`
}

type vmProfileScenario struct {
	Scenario      string   `json:"scenario"`
	Configuration string   `json:"configuration"`
	Runtime       string   `json:"runtime"`
	InstallerISO  string   `json:"installerISO"`
	Cases         []string `json:"cases"`
}

type caseCatalog struct {
	names []string
	seen  map[string]bool
	err   error
}

func (c *caseCatalog) RegisterTestCase(name string, _ core.TestCaseFunction) {
	if c.err != nil {
		return
	}
	if err := core.ValidateEntityName(name, "test case"); err != nil {
		c.err = err
		return
	}
	if c.seen[name] {
		c.err = fmt.Errorf("duplicate registered case %q", name)
		return
	}
	c.seen[name] = true
	c.names = append(c.names, name)
}

func vmCatalog(scenarios []core.Scenario, ring testrings.TestRing) (vmProfileCatalog, error) {
	catalog := vmProfileCatalog{SchemaVersion: 1, TestRing: ring.ToString()}
	names := make(map[string]bool)
	for _, candidate := range scenarios {
		sc, ok := candidate.(*scenario.TridentE2EScenario)
		if !ok || sc.HardwareType() != scenario.HardwareTypeVM || !sc.TestRings().Contains(ring) {
			continue
		}
		name := sc.Name()
		if names[name] {
			return catalog, fmt.Errorf("duplicate selected VM scenario %q", name)
		}
		names[name] = true
		config, _, _, err := scenario.ParseScenarioName(name)
		if err != nil {
			return catalog, err
		}
		cases := caseCatalog{seen: make(map[string]bool)}
		if err := sc.RegisterTestCases(&cases); err != nil {
			return catalog, fmt.Errorf("failed to catalog cases for %q: %w", name, err)
		}
		if cases.err != nil {
			return catalog, fmt.Errorf("invalid cases for %q: %w", name, cases.err)
		}
		if len(cases.names) == 0 {
			return catalog, fmt.Errorf("selected VM scenario %q has no cases", name)
		}
		catalog.Scenarios = append(catalog.Scenarios, vmProfileScenario{
			Scenario: name, Configuration: config,
			Runtime:      sc.RuntimeType().ToString(),
			InstallerISO: installerIsoName(config, sc.RuntimeType()),
			Cases:        cases.names,
		})
	}
	if len(catalog.Scenarios) == 0 {
		return catalog, fmt.Errorf("test ring %q selected no VM scenarios", ring.ToString())
	}
	slices.SortFunc(catalog.Scenarios, func(a, b vmProfileScenario) int {
		return strings.Compare(a.Scenario, b.Scenario)
	})
	return catalog, nil
}

// This function returns all e2e test scenarios that match the given hardware type,
// runtime type, and are enabled at the provided test ring.
func GetScenariosByHardwareAndRuntime(
	suite core.SuiteContext,
	hardware scenario.HardwareType,
	runtime trident.RuntimeType,
	testRing testrings.TestRing,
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
) (string, error) {
	output := make(outputMatrix)
	for _, scenarioName := range matchingScenarios {
		config, _, _, err := scenario.ParseScenarioName(scenarioName)
		if err != nil {
			return "", err
		}

		output[scenarioName] = matrixEntry{
			Scenario: scenarioName,
			Hardware: hardware.ToString(),
			Runtime:  runtime.ToString(),
			TestRing: testRing.ToString(),

			// Facts the pipeline needs about the scenario. They are derived
			// here, where the scenario name is composed, rather than being
			// parsed back out of it with sed in a pipeline step.
			ConfigurationName:     config,
			RuntimeEnvironment:    runtime.ToString(),
			DeploymentEnvironment: hardware.DeploymentEnvironment(),
			InstallerIsoName:      installerIsoName(config, runtime),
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

	// Emitted under the names the E2E test execution template consumes.
	ConfigurationName     string `json:"tridentConfigurationName"`
	RuntimeEnvironment    string `json:"tridentRuntimeEnv"`
	DeploymentEnvironment string `json:"tridentDeploymentEnv"`
	InstallerIsoName      string `json:"installerISOName"`
}

// Installer ISO names. The split configuration installs from its own ISO;
// everything else installs from the one matching its runtime.
const (
	splitConfigName       = "split"
	splitInstallerIso     = "trident-split-installer"
	hostInstallerIso      = "trident-installer"
	containerInstallerIso = "trident-container-installer"
)

func installerIsoName(config string, runtime trident.RuntimeType) string {
	switch {
	case config == splitConfigName:
		return splitInstallerIso
	case runtime == trident.RuntimeTypeContainer:
		return containerInstallerIso
	default:
		return hostInstallerIso
	}
}
