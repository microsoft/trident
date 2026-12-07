package acr

import (
	"os/exec"

	acrutil "tridenttools/storm/utils/acr"

	"github.com/sirupsen/logrus"
)

type AcrScriptSet struct {
	AcrPush   AcrPushScript   `cmd:"" help:"Pushes all specified images to the same repository in an ACR individually, with unique tags"`
	AcrDelete AcrDeleteScript `cmd:"" help:"Deletes images from an ACR"`
}

func generateTagBase(buildId, config, deploymentEnvironment, distro string) string {
	return acrutil.TagBase(buildId, config, deploymentEnvironment, distro)
}

func loginToACR(acrName string) error {
	logrus.Infof("Logging in to ACR: %s", acrName)
	cmd := exec.Command("az", "acr", "login", "-n", acrName)
	return cmd.Run()
}
