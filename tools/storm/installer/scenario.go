package installer

import (
	"context"
	"errors"
	"fmt"
	"os"
	"time"

	"github.com/microsoft/storm"
)

// Scenario boots the production console in a disposable VM; only Trident is fake.
type Scenario struct {
	storm.BaseScenario
	args struct {
		ISO             string        `name:"iso" required:"true" help:"Installer contract-test ISO built from this branch"`
		InstallerBinary string        `name:"installer-binary" help:"Optional guest-compatible installer executable to download through RCP"`
		NetworkCIDR     string        `name:"network-cidr" default:"192.168.248.0/24" help:"Unused private IPv4 /24; use a distinct subnet for parallel runs"`
		MemoryGiB       uint          `name:"memory-gib" default:"2"`
		CPUs            uint          `name:"cpus" default:"2"`
		Timeout         time.Duration `name:"timeout" default:"4m" help:"Deadline for each VM flow, including boot"`
		Flow            string        `name:"flow" enum:"all,host-config,stream-disk" default:"all"`
	}
}

func (*Scenario) Name() string { return "installer" }
func (s *Scenario) Args() any  { return &s.args }

func (s *Scenario) RegisterTestCases(r storm.TestRegistrar) error {
	r.RegisterTestCase("contract", s.run)
	return nil
}

func (s *Scenario) run(tc storm.TestCase) error {
	info, err := os.Stat(s.args.ISO)
	if err != nil {
		return err
	}
	if !info.Mode().IsRegular() || info.Size() == 0 {
		return fmt.Errorf("iso must be a nonempty regular file")
	}
	if s.args.Timeout <= 0 || s.args.MemoryGiB == 0 || s.args.CPUs == 0 {
		return fmt.Errorf("timeout, memory and CPU count must be positive")
	}
	for _, kind := range []flow{hostFlow, streamFlow} {
		if s.args.Flow != "all" && s.args.Flow != string(kind) {
			continue
		}
		ctx, cancel := context.WithTimeout(tc.Context(), s.args.Timeout)
		err := s.runFlow(ctx, tc, kind)
		cancel()
		if err != nil {
			return fmt.Errorf("%s: %w", kind, err)
		}
	}
	return nil
}

func (s *Scenario) runFlow(ctx context.Context, tc storm.TestCase, kind flow) (result error) {
	vm, err := s.createVM(ctx, tc, kind)
	if err != nil {
		return err
	}
	defer func() { result = errors.Join(result, vm.close()) }()
	if err := vm.boot(ctx, s.args.ISO, s.args.InstallerBinary); err != nil {
		return err
	}
	if err := vm.mock.waitCall(ctx, 1); err != nil {
		return err
	}
	if err := vm.connectSSH(ctx); err != nil {
		return err
	}
	if err := vm.watchReboot(ctx); err != nil {
		return err
	}
	// No request in this test may reach the real guest daemon.
	if out, err := vm.command("systemctl show tridentd.service -p ExecMainStartTimestampMonotonic --value"); err != nil || out != "0" {
		return fmt.Errorf("real tridentd unexpectedly started: %q, %v", out, err)
	}
	if kind == streamFlow {
		if err := vm.waitScreen(ctx, "INSTALLING"); err != nil {
			return err
		}
		vm.mock.finish()
		if err := vm.waitScreen(ctx, "INSTALLATION COMPLETE"); err != nil {
			return err
		}
		if err := vm.verifyOutput(); err != nil {
			return err
		}
		return vm.waitReboot(ctx)
	}
	if err := vm.waitScreen(ctx, "outcome is unknown"); err != nil {
		return err
	}
	if err := vm.key(keyEnter); err != nil {
		return err
	}
	if err := vm.waitScreen(ctx, "RECOVERY"); err != nil {
		return err
	}
	if err := vm.assertScreenLacks("Reboot", "Shutdown"); err != nil {
		return err
	}
	if err := vm.observeRunning(ctx, quietWindow); err != nil {
		return err
	}
	if err := vm.key(keyEnter); err != nil {
		return err
	}
	if err := vm.mock.waitCall(ctx, 2); err != nil {
		return err
	}
	if err := vm.waitScreen(ctx, failureMarker); err != nil {
		return err
	}
	if err := vm.assertScreenLacks(secretMarker); err != nil {
		return err
	}
	if err := vm.key(keyEnter); err != nil {
		return err
	}
	if err := vm.waitScreen(ctx, "RECOVERY"); err != nil {
		return err
	}
	if err := vm.waitScreen(ctx, "Shutdown"); err != nil {
		return err
	}
	if err := vm.observeRunning(ctx, quietWindow); err != nil {
		return err
	}
	if err := vm.key(keyEnter); err != nil {
		return err
	}
	if err := vm.mock.waitCall(ctx, 3); err != nil {
		return err
	}
	if err := vm.waitScreen(ctx, "INSTALLING"); err != nil {
		return err
	}
	if err := vm.checkTTY(true); err != nil {
		return err
	}
	if err := vm.key(keyCtrl, keyC); err != nil {
		return err
	}
	if err := vm.waitScreen(ctx, "INSTALLER MENU"); err != nil {
		return err
	}
	if err := vm.assertScreenLacks("Reboot", "Shutdown"); err != nil {
		return err
	}
	if err := vm.key(keyEnter); err != nil {
		return err
	}
	if err := vm.waitScreen(ctx, "INSTALLING"); err != nil {
		return err
	}
	if err := vm.shell(ctx); err != nil {
		return err
	}
	if err := vm.key(keyCtrl, keyC); err != nil {
		return err
	}
	if err := vm.checkTTY(false); err != nil {
		return err
	}
	if err := vm.exitShell(); err != nil {
		return err
	}
	if err := vm.waitScreen(ctx, "INSTALLING"); err != nil {
		return err
	}
	if err := vm.checkTTY(true); err != nil {
		return err
	}
	if err := vm.shell(ctx); err != nil {
		return err
	}
	vm.mock.finish()
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-vm.mock.completed:
	}
	if err := vm.waitSerial(ctx, "SUCCESS:"); err != nil {
		return err
	}
	if err := vm.verifyOutput(); err != nil {
		return err
	}
	// Longer than the installer's five-second countdown. Leaving the shell is
	// the positive control: it must then really reboot this disposable VM.
	if err := vm.observeRunning(ctx, rebootHoldWindow); err != nil {
		return err
	}
	if err := vm.exitShell(); err != nil {
		return err
	}
	return vm.waitReboot(ctx)
}
