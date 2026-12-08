package scenario

import (
	"testing"

	"github.com/alecthomas/kong"
)

func TestSecureBootOptions(t *testing.T) {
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
			s := &TridentE2EScenario{}
			parser, err := kong.New(s.Args())
			if err != nil {
				t.Fatal(err)
			}
			flags := append([]string{"--iso", "installer.iso"}, tc.flags...)
			if _, err := parser.Parse(flags); err != nil {
				t.Fatal(err)
			}
			if s.args.SecureBoot != tc.want {
				t.Fatalf("SecureBoot = %t, want %t", s.args.SecureBoot, tc.want)
			}
		})
	}
}
