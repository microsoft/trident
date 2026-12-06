package e2e

import (
	"os"
	"path/filepath"
	"slices"
	"testing"
	"tridenttools/storm/e2e/testrings"

	"github.com/microsoft/storm/pkg/storm/core"
	"github.com/sirupsen/logrus"
)

type catalogSuite struct {
	core.SuiteContext
	scenarios []core.Scenario
}

func (s catalogSuite) Scenarios() []core.Scenario {
	return s.scenarios
}

func (s catalogSuite) Logger() *logrus.Logger {
	return logrus.New()
}

func TestVMCatalogSelectedProfiles(t *testing.T) {
	discovered, err := DiscoverTridentScenarios(logrus.New())
	if err != nil {
		t.Fatal(err)
	}
	scenarios := make([]core.Scenario, len(discovered))
	for i := range discovered {
		scenarios[i] = &discovered[i]
	}
	for _, profile := range []struct {
		ring      testrings.TestRing
		host      int
		container int
		cases     int
	}{
		{testrings.TestRingPrE2e, 11, 13, 579},
		{testrings.TestRingCi, 16, 14, 729},
	} {
		t.Run(profile.ring.ToString(), func(t *testing.T) {
			catalog, err := vmCatalog(scenarios, profile.ring)
			if err != nil {
				t.Fatal(err)
			}
			names := make([]string, 0, len(catalog.Scenarios))
			runtimes := make(map[string]int)
			caseCount := 0
			for _, sc := range catalog.Scenarios {
				names = append(names, sc.Scenario)
				runtimes[sc.Runtime]++
				caseCount += len(sc.Cases)
				if sc.Scenario == "split_vm-host" && sc.InstallerISO != "trident-split-installer" {
					t.Fatalf("split scenario uses %q", sc.InstallerISO)
				}
				if sc.Scenario == "base_vm-container" && sc.InstallerISO != "trident-container-installer" {
					t.Fatalf("container scenario uses %q", sc.InstallerISO)
				}
			}
			if !slices.IsSorted(names) {
				t.Fatalf("scenario catalog is not deterministic: %v", names)
			}
			if runtimes["host"] != profile.host || runtimes["container"] != profile.container || caseCount != profile.cases {
				t.Fatalf("selected profile differs: runtimes=%v cases=%d", runtimes, caseCount)
			}
		})
	}
}

func TestVMCatalogRejectsEmptyAndDuplicateSelection(t *testing.T) {
	if _, err := vmCatalog(nil, testrings.TestRingCi); err == nil {
		t.Fatal("empty selection was accepted")
	}
	discovered, err := DiscoverTridentScenarios(logrus.New())
	if err != nil {
		t.Fatal(err)
	}
	scenarios := make([]core.Scenario, len(discovered))
	for i := range discovered {
		scenarios[i] = &discovered[i]
	}
	scenarios = append(scenarios, scenarios...)
	if _, err := vmCatalog(scenarios, testrings.TestRingCi); err == nil {
		t.Fatal("duplicate selection was accepted")
	}
}

func TestCaseCatalogRejectsMissingAndDuplicateNames(t *testing.T) {
	for _, name := range []string{"", "bad case", "install-os"} {
		cases := caseCatalog{seen: make(map[string]bool)}
		cases.RegisterTestCase("install-os", nil)
		cases.RegisterTestCase(name, nil)
		if cases.err == nil {
			t.Fatalf("invalid registered name %q was accepted", name)
		}
	}
}

func TestVMCatalogFileRejectsUnknownRingAndExistingOutput(t *testing.T) {
	output := filepath.Join(t.TempDir(), "catalog.json")
	command := TridentE2EScenarioMatrix{TestRing: "unknown", CatalogFile: output}
	if err := command.Run(catalogSuite{}); err == nil {
		t.Fatal("unknown catalog ring was accepted")
	}
	if _, err := os.Stat(output); !os.IsNotExist(err) {
		t.Fatalf("unknown ring created output: %v", err)
	}
	discovered, err := DiscoverTridentScenarios(logrus.New())
	if err != nil {
		t.Fatal(err)
	}
	scenarios := make([]core.Scenario, len(discovered))
	for i := range discovered {
		scenarios[i] = &discovered[i]
	}
	if err := os.WriteFile(output, []byte("existing report"), 0o600); err != nil {
		t.Fatal(err)
	}
	command.TestRing = testrings.TestRingCi
	if err := command.Run(catalogSuite{scenarios: scenarios}); err == nil {
		t.Fatal("existing output was overwritten")
	}
	content, err := os.ReadFile(output)
	if err != nil {
		t.Fatal(err)
	}
	if string(content) != "existing report" {
		t.Fatalf("existing output changed: %q", content)
	}
}
