package scenario

import "testing"

func TestVMResourceConfigDefaultsAndOwnedSelection(t *testing.T) {
	s := &TridentE2EScenario{name: "simple_vm-host"}
	config, err := s.vmResourceConfig()
	if err != nil {
		t.Fatal(err)
	}
	if config.Namespace != "trident-e2e-simple_vm-host" || config.StorageDirectory != "" ||
		config.IPNet.String() != "192.168.242.0/24" {
		t.Fatalf("legacy selection changed: %+v", config)
	}
	s.args.Namespace = "trident-b3-run-case"
	s.args.StorageDirectory = "/mnt/storage/trident-b3-run/guest-storage"
	s.args.Network = "192.168.7.0/24"
	config, err = s.vmResourceConfig()
	if err != nil {
		t.Fatal(err)
	}
	if config.Namespace != s.args.Namespace || config.StorageDirectory != s.args.StorageDirectory ||
		config.IPNet.String() != s.args.Network {
		t.Fatalf("owned selection was not carried verbatim: %+v", config)
	}
	if len(config.VMs) != 1 || !config.VMs[0].SecureBoot || !config.VMs[0].EmulatedTPM {
		t.Fatalf("owned selection weakened VM requirements: %+v", config.VMs)
	}
}

func TestVMResourceConfigRejectsInvalidNetworkBeforeLibvirt(t *testing.T) {
	for _, network := range []string{"not-cidr", "192.168.7.3/24", "fd00::/64", "192.168.7.0/31", "192.168.7.0/32"} {
		t.Run(network, func(t *testing.T) {
			s := &TridentE2EScenario{}
			s.args.Network = network
			if _, err := s.vmResourceConfig(); err == nil {
				t.Fatalf("invalid network %q was accepted", network)
			}
		})
	}
}

func TestVMResourceConfigRejectsEscapingNamespaceBeforeLibvirt(t *testing.T) {
	for _, namespace := range []string{".", "..", "../foreign", `run\foreign`} {
		t.Run(namespace, func(t *testing.T) {
			s := &TridentE2EScenario{}
			s.args.Namespace = namespace
			if _, err := s.vmResourceConfig(); err == nil {
				t.Fatalf("escaping namespace %q was accepted", namespace)
			}
		})
	}
}
