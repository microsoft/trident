package acr

import "fmt"

// TagBase preserves AZL3 coordinates and isolates concurrent AZL4 push/cleanup.
func TagBase(buildID, configuration, deploymentEnvironment, distro string) string {
	base := fmt.Sprintf("v%s.%s.%s", buildID, configuration, deploymentEnvironment)
	if distro == "azl4" {
		return base + ".azl4"
	}
	return base
}
