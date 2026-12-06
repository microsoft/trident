package validate

import (
	"fmt"
	"strings"

	"golang.org/x/crypto/ssh"

	"tridenttools/storm/utils/sshutils"
)

const (
	efiGlobalVariableGUID      = "8be4df61-93ca-11d2-aa0d-00e098032b8c"
	efiVariableAttributesBytes = 4
	tpmResourceManagerPath     = "/dev/tpmrm0"
)

func efivarBoolean(data string, expected byte) (byte, error) {
	if len(data) != efiVariableAttributesBytes+1 || data[efiVariableAttributesBytes] > 1 {
		return 0, fmt.Errorf("expected a boolean EFI variable with its four-byte attributes")
	}
	value := data[efiVariableAttributesBytes]
	if value != expected {
		return value, fmt.Errorf("got EFI variable value %d, expected %d", value, expected)
	}
	return value, nil
}

func ValidateSecureBoot(sa *SoftAsserter, client *ssh.Client) {
	for _, variable := range []struct {
		name     string
		expected byte
	}{
		{name: "SecureBoot", expected: 1},
		{name: "SetupMode", expected: 0},
	} {
		check := "firmware/" + variable.name
		path := "/sys/firmware/efi/efivars/" + variable.name + "-" + efiGlobalVariableGUID
		out, err := sshutils.RunCommand(client, "sudo -n cat -- "+sshutils.ShellQuote(path))
		if err != nil {
			sa.Fail(check, err)
			continue
		}
		if out.Status != 0 {
			sa.Failf(check, "read EFI variable exited %d: %s", out.Status, strings.TrimSpace(out.Stderr))
			continue
		}
		value, err := efivarBoolean(out.Stdout, variable.expected)
		if err != nil {
			sa.Fail(check, err)
			continue
		}
		sa.Passf(check, "EFI variable value=%d", value)
	}
	out, err := sshutils.RunCommand(client, "test -c "+sshutils.ShellQuote(tpmResourceManagerPath))
	if err != nil {
		sa.Fail("firmware/tpm-resource-manager", err)
	} else if out.Status != 0 {
		sa.Failf("firmware/tpm-resource-manager", "required character device %s is absent: status=%d", tpmResourceManagerPath, out.Status)
	} else {
		sa.Passf("firmware/tpm-resource-manager", "character device %s exists", tpmResourceManagerPath)
	}
}
