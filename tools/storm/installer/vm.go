package installer

import (
	"archive/tar"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"time"

	"tridenttools/pkg/isopatcher"
	"tridenttools/pkg/rcp/agent"
	"tridenttools/pkg/virtdeploy"
	"tridenttools/storm/utils/screenshot"
	"tridenttools/storm/utils/sshutils"

	"github.com/digitalocean/go-libvirt"
	"github.com/google/uuid"
	"github.com/microsoft/storm"
	"github.com/microsoft/storm/pkg/storm/artifacts"
	log "github.com/sirupsen/logrus"
	"golang.org/x/crypto/ssh"
	"google.golang.org/grpc"
	"gopkg.in/yaml.v3"
	"libvirt.org/go/libvirtxml"
)

const (
	pollInterval               = 200 * time.Millisecond
	quietWindow                = 2 * time.Second
	rebootHoldWindow           = 8 * time.Second
	uiWaitTimeout              = 20 * time.Second
	keyHoldMilliseconds        = 50
	keyEnter            uint32 = 28
	keyCtrl             uint32 = 29
	keyC                uint32 = 46
	keyS                uint32 = 31
	rcpPlaceholder             = "/trident_cdrom/rcp-agent.yaml"
)

type guestVM struct {
	namespace    string
	kind         flow
	lv           *libvirt.Libvirt
	domain       libvirt.Domain
	definition   *libvirtxml.Domain
	address      string
	gateway      string
	broker       artifacts.ArtifactBroker
	mock         *mockDaemon
	rpc          *grpc.Server
	http         *http.Server
	servers      sync.WaitGroup
	ssh          *ssh.Client
	sshKey       []byte
	publicKey    []byte
	screen       string
	serialPath   string
	serial       serialCapture
	cancelSerial context.CancelFunc
	serialDone   chan struct{}
	consoleDir   string
	stopContext  func() bool
	stopSSH      func() bool
	cancelEvents context.CancelFunc
	reboots      <-chan interface{}
	started      bool
}

func (s *Scenario) createVM(ctx context.Context, tc storm.TestCase, kind flow) (_ *guestVM, result error) {
	ip, subnet, err := net.ParseCIDR(s.args.NetworkCIDR)
	if err != nil {
		return nil, err
	}
	ones, bits := subnet.Mask.Size()
	if !ip.IsPrivate() || bits != 32 || ones != 24 {
		return nil, fmt.Errorf("network-cidr must be an unused private IPv4 /24")
	}
	namespace := "installer-test-" + uuid.NewString()
	defer func() {
		if result != nil {
			result = errors.Join(result, virtdeploy.DeleteResources(namespace))
		}
	}()
	resources, err := virtdeploy.CreateResources(virtdeploy.VirtDeployConfig{
		Namespace: namespace, IPNet: *subnet,
		VMs: []virtdeploy.VirtDeployVM{{Cpus: s.args.CPUs, Mem: s.args.MemoryGiB, Disks: []uint{2}}},
	})
	if err != nil {
		return nil, err
	}
	uri, err := url.Parse(string(libvirt.QEMUSystem))
	if err != nil {
		return nil, err
	}
	lv, err := libvirt.ConnectToURI(uri)
	if err != nil {
		return nil, err
	}
	success := false
	defer func() {
		if !success {
			_ = lv.Disconnect()
		}
	}()
	info := resources.VMs[0]
	networkName := info.Definition.Devices.Interfaces[0].Source.Network.Network
	network, err := lv.NetworkLookupByName(networkName)
	if err != nil {
		return nil, err
	}
	raw, err := lv.NetworkGetXMLDesc(network, 0)
	if err != nil {
		return nil, err
	}
	var definition libvirtxml.Network
	if err := definition.Unmarshal(raw); err != nil {
		return nil, err
	}
	if len(definition.IPs) != 1 {
		return nil, fmt.Errorf("expected one test network gateway")
	}
	privateKey, publicKey, err := sshutils.GenerateRsaKeyPair(4096)
	if err != nil {
		return nil, err
	}
	consoleDir, err := os.MkdirTemp("", "installer-console-")
	if err != nil {
		return nil, err
	}
	serialPath := filepath.Join(consoleDir, "serial.log")
	defer func() {
		if !success {
			_ = os.Remove(serialPath)
			_ = os.Remove(consoleDir)
		}
	}()
	if err := os.Chmod(consoleDir, 0755); err != nil {
		return nil, err
	}
	serial, err := os.OpenFile(serialPath, os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		return nil, err
	}
	if err := errors.Join(serial.Chmod(0666), serial.Close()); err != nil {
		return nil, err
	}
	vm := &guestVM{
		namespace: namespace, kind: kind, lv: lv, domain: info.Domain, definition: info.Definition,
		address: info.IPAddress, gateway: definition.IPs[0].Address, broker: tc.ArtifactBroker(),
		mock: newMock(kind), sshKey: privateKey, publicKey: publicKey,
		serialPath: serialPath, consoleDir: consoleDir,
	}
	vm.stopContext = context.AfterFunc(ctx, func() {
		_ = lv.Disconnect()
	})
	success = true
	return vm, nil
}

func (vm *guestVM) boot(ctx context.Context, imagePath, installerPath string) error {
	listener, err := net.Listen("tcp", net.JoinHostPort(vm.gateway, "0"))
	if err != nil {
		return err
	}
	vm.rpc = grpc.NewServer()
	vm.mock.register(vm.rpc)
	vm.servers.Add(1)
	go func() {
		defer vm.servers.Done()
		if err := vm.rpc.Serve(listener); err != nil && !errors.Is(err, grpc.ErrServerStopped) {
			_ = vm.mock.reject(err)
		}
	}()
	grpcEndpoint := "http://" + listener.Addr().String()
	httpListener, err := net.Listen("tcp", net.JoinHostPort(vm.gateway, "0"))
	if err != nil {
		return err
	}
	baseURL := "http://" + httpListener.Addr().String()
	files := map[string][]byte{
		"/installer.toml": []byte(fmt.Sprintf("mode = 'autorun'\n[autorun]\nreboot = true\n[media]\nmountPath = '/run'\ncosiDirectory = 'installer-test/cosi'\n[internalParams]\ngrpcEndpoint = %q\n", grpcEndpoint)),
		"/key.pub":        vm.publicKey,
	}
	config := agent.RcpAgentConfiguration{StartService: "trident-installer.service"}
	download := func(route, destination string, mode os.FileMode) {
		config.AdditionalFiles = append(config.AdditionalFiles, agent.RcpAdditionalFile{DownloadUrl: baseURL + route, Destination: destination, Mode: mode})
	}
	download("/installer.toml", "/etc/trident/installer.toml", 0600)
	download("/key.pub", "/root/.ssh/authorized_keys", 0600)
	if vm.kind == hostFlow {
		files["/host.yaml"] = []byte(hostConfiguration)
		download("/host.yaml", "/etc/trident/config.yaml", 0600)
	} else {
		var buffer bytes.Buffer
		writer := tar.NewWriter(&buffer)
		if err := writer.WriteHeader(&tar.Header{Name: "metadata.json", Mode: 0600, Size: int64(len(cosiMetadata))}); err != nil {
			return err
		}
		if _, err := writer.Write([]byte(cosiMetadata)); err != nil {
			return err
		}
		if err := writer.Close(); err != nil {
			return err
		}
		files["/image.cosi"] = buffer.Bytes()
		download("/image.cosi", "/run/installer-test/cosi/test.cosi", 0600)
	}
	if installerPath != "" {
		files["/installer"], err = os.ReadFile(installerPath)
		if err != nil {
			return err
		}
		download("/installer", "/usr/bin/trident-installer", 0755)
	}
	files["/ready"] = []byte("ready\n")
	download("/ready", "/run/installer-test/ready", 0600)
	bootstrap, err := yaml.Marshal(config)
	if err != nil {
		return err
	}
	iso, err := os.ReadFile(imagePath)
	if err != nil {
		return err
	}
	if err := isopatcher.PatchFile(iso, rcpPlaceholder, bootstrap); err != nil {
		return err
	}
	mux := http.NewServeMux()
	for route, data := range files {
		mux.HandleFunc(route, func(w http.ResponseWriter, r *http.Request) {
			if _, err := w.Write(data); err != nil {
				log.Warnf("Serving installer fixture %s: %v", route, err)
			}
		})
	}
	vm.http = &http.Server{Handler: mux, ReadHeaderTimeout: 10 * time.Second}
	vm.servers.Add(1)
	go func() {
		defer vm.servers.Done()
		if err := vm.http.Serve(httpListener); err != nil && !errors.Is(err, http.ErrServerClosed) {
			_ = vm.mock.reject(err)
		}
	}()
	domain := vm.definition
	domain.OS.BootDevices = []libvirtxml.DomainBootDevice{{Dev: "cdrom"}}
	domain.OnReboot = "restart"
	domain.Devices.Serials[0].Log.File = vm.serialPath
	disk, err := vm.lv.StorageVolLookupByPath(domain.Devices.Disks[0].Source.File.File)
	if err != nil {
		return err
	}
	pool, err := vm.lv.StoragePoolLookupByVolume(disk)
	if err != nil {
		return err
	}
	volume, err := vm.lv.StorageVolCreateXML(pool, fmt.Sprintf(
		"<volume><name>%s-installer.iso</name><capacity unit='bytes'>%d</capacity><target><format type='raw'/></target></volume>",
		vm.namespace, len(iso),
	), 0)
	if err != nil {
		return err
	}
	if err := vm.lv.StorageVolUpload(volume, bytes.NewReader(iso), 0, uint64(len(iso)), 0); err != nil {
		return err
	}
	isoPath, err := vm.lv.StorageVolGetPath(volume)
	if err != nil {
		return err
	}
	found := false
	for index := range domain.Devices.Disks {
		disk := &domain.Devices.Disks[index]
		if disk.Device != "cdrom" {
			continue
		}
		disk.Source = &libvirtxml.DomainDiskSource{File: &libvirtxml.DomainDiskSourceFile{File: isoPath}}
		found = true
		break
	}
	if !found {
		return fmt.Errorf("test VM has no CD-ROM bay")
	}
	xml, err := domain.Marshal()
	if err != nil {
		return err
	}
	vm.domain, err = vm.lv.DomainDefineXML(xml)
	if err != nil {
		return err
	}
	if err := vm.lv.DomainCreate(vm.domain); err != nil {
		return err
	}
	vm.started = true
	return vm.captureSerial(ctx)
}

func (vm *guestVM) connectSSH(ctx context.Context) error {
	client, err := sshutils.CreateSshClientWithRedial(ctx, time.Second, sshutils.SshClientConfig{
		User: "root", Host: vm.address, PrivateKey: vm.sshKey, Timeout: 5 * time.Second,
	})
	if err != nil {
		return err
	}
	vm.ssh = client
	vm.stopSSH = context.AfterFunc(ctx, func() { _ = client.Close() })
	return nil
}

func (vm *guestVM) watchReboot(ctx context.Context) error {
	eventCtx, cancel := context.WithCancel(ctx)
	events, err := vm.lv.SubscribeEvents(eventCtx, libvirt.DomainEventIDReboot, libvirt.OptDomain{vm.domain})
	if err != nil {
		cancel()
		return err
	}
	vm.cancelEvents, vm.reboots = cancel, events
	return nil
}

func (vm *guestVM) command(command string) (string, error) {
	output, err := sshutils.CommandOutput(vm.ssh, command)
	return strings.TrimSpace(output), err
}

func (vm *guestVM) wait(ctx context.Context, check func() (bool, error)) error {
	ticker := time.NewTicker(pollInterval)
	defer ticker.Stop()
	for {
		if _, _, err := vm.mock.evidence(); err != nil {
			return err
		}
		ok, err := check()
		if err != nil {
			return err
		}
		if ok {
			return nil
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-ticker.C:
		}
	}
}

func (vm *guestVM) waitScreen(ctx context.Context, marker string) error {
	ctx, cancel := context.WithTimeout(ctx, uiWaitTimeout)
	defer cancel()
	err := vm.wait(ctx, func() (bool, error) {
		raw, err := sshutils.CommandOutput(vm.ssh, "cat /dev/vcsa1")
		if err != nil {
			return false, err
		}
		vm.screen, err = consoleText([]byte(raw))
		if err != nil {
			return false, err
		}
		return strings.Contains(strings.Join(strings.Fields(vm.screen), " "), marker), nil
	})
	vm.broker.PublishArtifactData(string(vm.kind)+"/screen.txt", []byte(vm.screen))
	if err != nil {
		return fmt.Errorf("waiting for console %q: %w", marker, err)
	}
	return nil
}

func consoleText(raw []byte) (string, error) {
	if len(raw) < 4 {
		return "", fmt.Errorf("console header is incomplete")
	}
	rows, columns := int(raw[0]), int(raw[1])
	if rows == 0 || columns == 0 || len(raw) != 4+2*rows*columns {
		return "", fmt.Errorf("invalid console dimensions or payload")
	}
	var text strings.Builder
	for row := 0; row < rows; row++ {
		for column := 0; column < columns; column++ {
			text.WriteByte(raw[4+2*(row*columns+column)])
		}
		text.WriteByte('\n')
	}
	return text.String(), nil
}

func (vm *guestVM) assertScreenLacks(markers ...string) error {
	for _, marker := range markers {
		if strings.Contains(vm.screen, marker) {
			return fmt.Errorf("unexpected console text %q", marker)
		}
	}
	return nil
}

func (vm *guestVM) key(keys ...uint32) error {
	if err := vm.lv.DomainSendKey(vm.domain, uint32(libvirt.KeycodeSetLinux), keyHoldMilliseconds, keys, 0); err != nil {
		return err
	}
	// Key release is asynchronous; do not let Ctrl leak into the next input.
	time.Sleep(2 * keyHoldMilliseconds * time.Millisecond)
	return nil
}

func (vm *guestVM) shell(ctx context.Context) error {
	if err := vm.key(keyS); err != nil {
		return err
	}
	if err := vm.waitScreen(ctx, "Shell: type exit to return"); err != nil {
		return err
	}
	ctx, cancel := context.WithTimeout(ctx, uiWaitTimeout)
	defer cancel()
	return vm.wait(ctx, func() (bool, error) { return vm.ttyState(false) })
}

func (vm *guestVM) exitShell() error {
	// Linux input-event codes for "exit" and Enter; each call is a key press/release.
	for _, key := range []uint32{18, 45, 23, 20, keyEnter} {
		if err := vm.key(key); err != nil {
			return err
		}
	}
	return nil
}

func (vm *guestVM) checkTTY(raw bool) error {
	ok, err := vm.ttyState(raw)
	if err != nil {
		return err
	}
	if !ok {
		return fmt.Errorf("tty1 foreground owner or signal mode is wrong (UI=%v)", raw)
	}
	return nil
}

func (vm *guestVM) ttyState(raw bool) (bool, error) {
	active, err := vm.command("cat /sys/class/tty/tty0/active")
	if err != nil {
		return false, err
	}
	if active != "tty1" {
		return false, fmt.Errorf("active VT is %q, expected tty1", active)
	}
	pidText, err := vm.command("systemctl show trident-installer.service -p MainPID --value")
	if err != nil {
		return false, err
	}
	pid, err := strconv.Atoi(pidText)
	if err != nil || pid <= 0 {
		return false, fmt.Errorf("invalid installer PID %q", pidText)
	}
	groups, err := vm.command(fmt.Sprintf("ps -p %d -o pgid=,tpgid=", pid))
	if err != nil {
		return false, err
	}
	fields := strings.Fields(groups)
	if len(fields) != 2 {
		return false, fmt.Errorf("invalid foreground groups %q", groups)
	}
	mode, err := vm.command("stty -F /dev/tty1 -a")
	if err != nil {
		return false, err
	}
	vm.broker.PublishArtifactData(string(vm.kind)+"/tty-state.txt", []byte(fmt.Sprintf("VT: %s\nPID: %d\nPGID/TPGID: %s\n%s\n", active, pid, groups, mode)))
	return terminalModeMatches(mode, raw) && (fields[0] == fields[1]) == raw, nil
}

func terminalModeMatches(mode string, ui bool) bool {
	signalsDisabled := strings.Contains(mode, "-isig")
	// Bash readline can itself disable ICANON and ECHO at the prompt. ISIG
	// distinguishes its signal handling from the installer's raw input.
	if !ui {
		return !signalsDisabled
	}
	return signalsDisabled && strings.Contains(mode, "-icanon")
}

func (vm *guestVM) observeRunning(ctx context.Context, duration time.Duration) error {
	until := time.Now().Add(duration)
	return vm.wait(ctx, func() (bool, error) {
		select {
		case <-vm.reboots:
			return false, fmt.Errorf("VM rebooted before the installer was allowed to reboot")
		default:
		}
		state, _, err := vm.lv.DomainGetState(vm.domain, 0)
		if err != nil {
			return false, err
		}
		if state != int32(libvirt.DomainRunning) {
			return false, fmt.Errorf("VM stopped without an authorized reboot")
		}
		return time.Now().After(until), nil
	})
}

func (vm *guestVM) waitReboot(ctx context.Context) error {
	select {
	case <-ctx.Done():
		return fmt.Errorf("installer did not reboot: %w", ctx.Err())
	case _, ok := <-vm.reboots:
		if !ok {
			return fmt.Errorf("reboot event stream closed")
		}
	case err := <-vm.mock.errors:
		return err
	}
	return nil
}

func (vm *guestVM) verifyOutput() error {
	private, err := vm.command("cat /var/log/trident-installer.log")
	if err != nil {
		return err
	}
	vm.broker.PublishArtifactData(string(vm.kind)+"/installer.log", []byte(private))
	if !strings.Contains(private, logMarker) || strings.Contains(private, secretMarker) {
		return fmt.Errorf("private log is missing daemon output or contains an unredacted query")
	}
	serial := vm.serial.snapshot()
	vm.broker.PublishArtifactData(string(vm.kind)+"/serial.log", serial)
	return validateSerial(serial)
}

func (vm *guestVM) close() error {
	var cleanupErr error
	if vm.stopContext != nil {
		vm.stopContext()
	}
	if vm.ssh != nil {
		if vm.stopSSH != nil {
			vm.stopSSH()
		}
		_ = vm.ssh.Close()
		_ = vm.ssh.Wait()
	}
	if vm.cancelEvents != nil {
		vm.cancelEvents()
		deadline := time.NewTimer(5 * time.Second)
	drain:
		for {
			select {
			case _, ok := <-vm.reboots:
				if !ok {
					break drain
				}
			case <-deadline.C:
				cleanupErr = fmt.Errorf("timed out draining reboot subscription")
				break drain
			}
		}
		deadline.Stop()
	}
	if vm.started {
		if state, _, err := vm.lv.DomainGetState(vm.domain, 0); err == nil && state == int32(libvirt.DomainRunning) {
			var image bytes.Buffer
			if err := screenshot.CapturePng(vm.lv, vm.domain, &image); err != nil {
				log.Warnf("Could not capture installer screen: %v", err)
			} else {
				vm.broker.PublishArtifactData(string(vm.kind)+"/screen.png", image.Bytes())
			}
		}
		vm.broker.PublishArtifactData(string(vm.kind)+"/serial.log", vm.serial.snapshot())
	}
	requests, idle, mockErr := vm.mock.evidence()
	evidence, err := json.MarshalIndent(struct {
		Requests   []requestEvidence `json:"requests"`
		IdleChecks int               `json:"idleChecks"`
	}{requests, idle}, "", "  ")
	if err == nil {
		vm.broker.PublishArtifactData(string(vm.kind)+"/requests.json", evidence)
	}
	if vm.rpc != nil {
		vm.rpc.Stop()
	}
	if vm.http != nil {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		shutdownErr := vm.http.Shutdown(ctx)
		cancel()
		err = errors.Join(err, shutdownErr)
		if shutdownErr != nil {
			err = errors.Join(err, vm.http.Close())
		}
	}
	vm.servers.Wait()
	if vm.cancelSerial != nil {
		vm.cancelSerial()
		select {
		case <-vm.serialDone:
		case <-time.After(5 * time.Second):
			err = errors.Join(err, fmt.Errorf("timed out closing serial capture"))
		}
	}
	err = errors.Join(err, mockErr, cleanupErr, virtdeploy.DeleteResources(vm.namespace), vm.lv.Disconnect())
	for _, path := range []string{vm.serialPath, vm.consoleDir} {
		if removeErr := os.Remove(path); removeErr != nil && !errors.Is(removeErr, os.ErrNotExist) {
			err = errors.Join(err, removeErr)
		}

	}
	return err
}
