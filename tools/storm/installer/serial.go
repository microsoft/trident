package installer

import (
	"bytes"
	"context"
	"fmt"
	"net/url"
	"sync"
	"time"

	"github.com/digitalocean/go-libvirt"
	log "github.com/sirupsen/logrus"
)

type serialCapture struct {
	mu   sync.Mutex
	data bytes.Buffer
}

func (s *serialCapture) Write(data []byte) (int, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.data.Write(data)
}

func (s *serialCapture) snapshot() []byte {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]byte(nil), s.data.Bytes()...)
}

// Libvirt changes serial-file ownership, so capture through its console stream
// on a separate connection instead of depending on host filesystem permissions.
func (vm *guestVM) captureSerial(ctx context.Context) error {
	uri, err := url.Parse(string(libvirt.QEMUSystem))
	if err != nil {
		return err
	}
	connection, err := libvirt.ConnectToURI(uri)
	if err != nil {
		return err
	}
	captureCtx, cancel := context.WithCancel(ctx)
	vm.cancelSerial = cancel
	vm.serialDone = make(chan struct{})
	disconnected := make(chan struct{})
	stop := context.AfterFunc(captureCtx, func() {
		defer close(disconnected)
		_ = connection.Disconnect()
	})
	go func() {
		defer close(vm.serialDone)
		defer func() {
			if stop() {
				_ = connection.Disconnect()
			} else {
				// Cancellation's closer must finish before the test reports cleanup.
				<-disconnected
			}
		}()
		for captureCtx.Err() == nil {
			err := connection.DomainOpenConsole(vm.domain, nil, &vm.serial, uint32(libvirt.DomainConsoleForce))
			if captureCtx.Err() != nil || len(vm.serial.snapshot()) > 0 {
				return
			}
			if err != nil {
				log.Warnf("Waiting for guest serial console: %v", err)
			}
			select {
			case <-captureCtx.Done():
				return
			case <-time.After(pollInterval):
			}
		}
	}()
	return nil
}

func (vm *guestVM) waitSerial(ctx context.Context, marker string) error {
	ctx, cancel := context.WithTimeout(ctx, uiWaitTimeout)
	defer cancel()
	return vm.wait(ctx, func() (bool, error) {
		select {
		case <-vm.serialDone:
			return false, fmt.Errorf("serial console closed before %q", marker)
		default:
		}
		return bytes.Contains(vm.serial.snapshot(), []byte(marker)), nil
	})
}

func validateSerial(data []byte) error {
	index := bytes.Index(data, []byte(logMarker))
	if index < 0 {
		return fmt.Errorf("serial mirror did not receive daemon output")
	}
	index = bytes.LastIndexByte(data[:index], '\n') + 1
	data = data[index:]
	for _, forbidden := range []string{"\x1b[?1049h", "\x1b[?1047h", "\x1b]P", "88888888888", secretMarker, "login:"} {
		if bytes.Contains(data, []byte(forbidden)) {
			return fmt.Errorf("serial output contains forbidden TUI, secret or login text %q", forbidden)
		}
	}
	// Firmware and systemd can decorate their own output, including services
	// started by SSH. Only installer-owned records promise to be plain text.
	for _, line := range bytes.Split(data, []byte("\n")) {
		if (bytes.Contains(line, []byte("[INST:")) || bytes.Contains(line, []byte("[TRIDENT:"))) && bytes.ContainsRune(line, '\x1b') {
			return fmt.Errorf("installer serial record contains an escape sequence")
		}
	}
	return nil
}
