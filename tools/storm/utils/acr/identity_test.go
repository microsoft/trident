package acr

import "testing"

func TestDistroTagIsolationPreservesAzl3Coordinates(t *testing.T) {
	for _, configuration := range []string{"misc", "extensions"} {
		three := TagBase("42", configuration, "virtualMachine", "azl3")
		four := TagBase("42", configuration, "virtualMachine", "azl4")
		if three != "v42."+configuration+".virtualMachine" {
			t.Fatalf("AZL3 coordinates changed: %s", three)
		}
		if four != three+".azl4" {
			t.Fatalf("push/cleanup coordinates are not distro-isolated: %s %s", three, four)
		}
	}
}
