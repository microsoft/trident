package rollback

import (
	"testing"

	"github.com/alecthomas/kong"
)

func TestRollbackDistroArgument(t *testing.T) {
	for _, tc := range []struct {
		name    string
		flags   []string
		want    string
		invalid bool
	}{
		{"legacy default", nil, "azl3", false},
		{"native AZL4 pipeline", []string{"--distro", "azl4", "--verbose", "--secure-boot"}, "azl4", false},
		{"unknown distribution", []string{"--distro", "unknown"}, "", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var args TridentRollbackScenarioArgs
			parser, err := kong.New(&args)
			if err != nil {
				t.Fatal(err)
			}
			flags := append([]string{"--artifacts-dir", "inputs", "--output-path", "results", "--platform", "qemu"}, tc.flags...)
			_, err = parser.Parse(flags)
			if tc.invalid {
				if err == nil {
					t.Fatal("unknown distribution accepted")
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			if args.Distro != tc.want {
				t.Fatalf("distribution = %q, want %q", args.Distro, tc.want)
			}
		})
	}
}
