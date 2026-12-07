package scenario

import (
	"testing"

	"tridenttools/pkg/hostconfig"
	"tridenttools/storm/e2e/testrings"
	"tridenttools/storm/utils/trident"
)

func TestDistroAndSecureBootDefaults(t *testing.T) {
	hc, err := hostconfig.NewHostConfigFromYaml([]byte("storage: {}\n"))
	if err != nil {
		t.Fatal(err)
	}
	disabled := false
	for _, tc := range []struct {
		name       string
		params     TridentE2EHostConfigParams
		distro     string
		secureBoot bool
	}{
		{"legacy", TridentE2EHostConfigParams{}, "azl3", true},
		{"azl4", TridentE2EHostConfigParams{Distro: "azl4", SecureBoot: &disabled}, "azl4", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s, err := NewTridentE2EScenario("test", nil, hc, tc.params,
				HardwareTypeVM, trident.RuntimeTypeHost, testrings.TestRingSet{testrings.TestRingPrE2e})
			if err != nil {
				t.Fatal(err)
			}
			s.args.SecureBoot = true
			if s.Distro() != tc.distro || s.secureBootEnabled() != tc.secureBoot {
				t.Fatalf("unexpected distro/Secure Boot: %s/%t", s.Distro(), s.secureBootEnabled())
			}
		})
	}
}

func TestRejectUnsupportedDistroCoverage(t *testing.T) {
	hc, err := hostconfig.NewHostConfigFromYaml([]byte("storage: {}\n"))
	if err != nil {
		t.Fatal(err)
	}
	for _, tc := range []struct {
		name     string
		params   TridentE2EHostConfigParams
		hardware HardwareType
		runtime  trident.RuntimeType
	}{
		{"unknown", TridentE2EHostConfigParams{Distro: "typo"}, HardwareTypeVM, trident.RuntimeTypeHost},
		{"azl4-without-runtime", TridentE2EHostConfigParams{Distro: "azl4"}, HardwareTypeVM, trident.RuntimeTypeNone},
		{"azl4-unknown-hardware", TridentE2EHostConfigParams{Distro: "azl4"}, HardwareType("unknown"), trident.RuntimeTypeHost},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if _, err := NewTridentE2EScenario("test", nil, hc, tc.params,
				tc.hardware, tc.runtime, nil); err == nil {
				t.Fatal("unsupported distro coverage accepted")
			}
		})
	}
}

func TestAzl4GrubVmContainerAccepted(t *testing.T) {
	hc, err := hostconfig.NewHostConfigFromYaml([]byte("storage: {}\n"))
	if err != nil {
		t.Fatal(err)
	}
	disabled := false
	s, err := NewTridentE2EScenario("root-verity-azl4", nil, hc,
		TridentE2EHostConfigParams{Distro: "azl4", SecureBoot: &disabled},
		HardwareTypeVM, trident.RuntimeTypeContainer, nil)
	if err != nil {
		t.Fatal(err)
	}
	if s.Distro() != "azl4" || s.RuntimeType() != trident.RuntimeTypeContainer || s.secureBootEnabled() {
		t.Fatal("incorrect AZL4 GRUB container defaults")
	}
}

func TestAzl4UkiVmRuntimesKeepSecureBootAndCertificateRequirements(t *testing.T) {
	hc, err := hostconfig.NewHostConfigFromYaml([]byte("storage: {}\n"))
	if err != nil {
		t.Fatal(err)
	}
	for _, runtime := range []trident.RuntimeType{trident.RuntimeTypeHost, trident.RuntimeTypeContainer} {
		t.Run(runtime.ToString(), func(t *testing.T) {
			s, err := NewTridentE2EScenario("usr-verity-azl4", nil, hc,
				TridentE2EHostConfigParams{Distro: "azl4", IsUki: true},
				HardwareTypeVM, runtime, nil)
			if err != nil {
				t.Fatal(err)
			}
			s.args.SecureBoot = true
			if s.Distro() != "azl4" || !s.configParams.IsUki || !s.secureBootEnabled() {
				t.Fatal("AZL4 UKI defaults must retain Secure Boot")
			}
			if _, err := s.signingCertFile(); err == nil {
				t.Fatal("AZL4 UKI must require the image signing certificate")
			}
		})
	}
}

func TestSecureBootSelectionRespectsScenarioPolicy(t *testing.T) {
	enabled, disabled := true, false
	for _, tc := range []struct {
		name     string
		selected bool
		policy   *bool
		want     bool
	}{
		{"default enabled", true, nil, true},
		{"default disabled", false, nil, false},
		{"scenario disabled", true, &disabled, false},
		{"selection disabled", false, &enabled, false},
		{"both enabled", true, &enabled, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s := &TridentE2EScenario{
				configParams: TridentE2EHostConfigParams{Distro: "azl4", IsUki: true, SecureBoot: tc.policy},
			}
			s.args.SecureBoot = tc.selected
			if got := s.secureBootEnabled(); got != tc.want {
				t.Fatalf("effective Secure Boot = %t, want %t", got, tc.want)
			}
			_, err := s.signingCertFile()
			if (err != nil) != tc.want {
				t.Fatalf("certificate validation error = %v, Secure Boot = %t", err, tc.want)
			}
		})
	}
}

func TestAzl4BaremetalRuntimesAccepted(t *testing.T) {
	hc, err := hostconfig.NewHostConfigFromYaml([]byte("storage: {}\n"))
	if err != nil {
		t.Fatal(err)
	}

	for _, runtime := range []trident.RuntimeType{trident.RuntimeTypeHost, trident.RuntimeTypeContainer} {
		t.Run(runtime.ToString(), func(t *testing.T) {
			if _, err := NewTridentE2EScenario("base-azl4", nil, hc,
				TridentE2EHostConfigParams{Distro: "azl4"},
				HardwareTypeBM, runtime, nil); err != nil {
				t.Fatal(err)
			}
		})
	}
}
