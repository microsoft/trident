package agent

import "testing"

func TestBootstrapServiceValidation(t *testing.T) {
	for _, test := range []struct {
		name   string
		config RcpAgentConfiguration
		valid  bool
	}{
		{"legacy default", RcpAgentConfiguration{}, true},
		{"installer", RcpAgentConfiguration{StartService: "trident-installer.service"}, true},
		{"proxy", RcpAgentConfiguration{ClientAddress: "runner:1234"}, true},
		{"ambiguous", RcpAgentConfiguration{ClientAddress: "runner:1234", StartService: "trident-installer.service"}, false},
		{"option", RcpAgentConfiguration{StartService: "--bad.service"}, false},
		{"path", RcpAgentConfiguration{StartService: "/tmp/bad.service"}, false},
	} {
		t.Run(test.name, func(t *testing.T) {
			err := test.config.Validate()
			if (err == nil) != test.valid {
				t.Fatalf("Validate() = %v, valid = %v", err, test.valid)
			}
		})
	}
}
