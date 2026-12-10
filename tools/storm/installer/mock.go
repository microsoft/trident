// Package installer tests the real installer against a scripted Trident daemon.
package installer

import (
	"context"
	"crypto/sha512"
	"fmt"
	"reflect"
	"sync"

	v1 "github.com/microsoft/trident/proto/go/tridentpbv1"
	preview "github.com/microsoft/trident/proto/go/tridentpbv1preview"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"gopkg.in/yaml.v3"
)

type flow string

const (
	hostFlow          flow = "host-config"
	streamFlow        flow = "stream-disk"
	failureMarker          = "installer test servicing failure"
	logMarker              = "INSTALLER_TEST_LOG"
	secretMarker           = "must-not-appear"
	streamURL              = "file:///run/installer-test/cosi/test.cosi"
	cosiMetadata           = `{"version":"1.2","disk":{"size":1073741824},"images":[{}]}`
	hostConfiguration      = `storage:
  disks:
    - id: os
      device: /dev/sda
      partitionTableType: gpt
      partitions:
        - id: esp
          type: esp
          size: 192M
        - id: root
          type: root
          size: 1G
  filesystems:
    - deviceId: esp
      mountPoint:
        path: /boot/efi
    - deviceId: root
      mountPoint:
        path: /
image:
  url: https://example.test/installer.cosi
  sha384: ignored
os:
  hostname: installer-contract-test
`
)

type requestEvidence struct {
	Method string `json:"method"`
	YAML   string `json:"hostConfiguration,omitempty"`
	URL    string `json:"url,omitempty"`
	Hash   string `json:"hash,omitempty"`
	Reboot string `json:"reboot"`
}

// mockDaemon implements only the installer's wire contract, never storage operations.
type mockDaemon struct {
	preview.UnimplementedInstallServiceServer
	preview.UnimplementedStatusServiceServer
	v1.UnimplementedStreamingServiceServer
	kind        flow
	mu          sync.Mutex
	requests    []requestEvidence
	idleChecks  int
	failure     error
	calls       chan int
	errors      chan error
	release     chan struct{}
	releaseOnce sync.Once
	completed   chan struct{}
}

func newMock(kind flow) *mockDaemon {
	return &mockDaemon{
		kind: kind, calls: make(chan int, 4), errors: make(chan error, 1),
		release: make(chan struct{}), completed: make(chan struct{}),
	}
}

func (m *mockDaemon) register(server *grpc.Server) {
	preview.RegisterInstallServiceServer(server, m)
	preview.RegisterStatusServiceServer(server, m)
	v1.RegisterStreamingServiceServer(server, m)
}

func (m *mockDaemon) reject(err error) error {
	m.mu.Lock()
	if m.failure == nil {
		m.failure = err
		m.errors <- err
	}
	m.mu.Unlock()
	return status.Error(codes.InvalidArgument, err.Error())
}

func (m *mockDaemon) Install(req *preview.InstallRequest, stream grpc.ServerStreamingServer[v1.ServicingResponse]) error {
	if m.kind != hostFlow || req.GetStage().GetConfig() == nil || req.GetFinalize().GetReboot().GetHandling() != v1.RebootHandling_CALLER_HANDLES_REBOOT {
		return m.reject(fmt.Errorf("unexpected Install request or reboot ownership"))
	}
	var hc, expected any
	raw := req.GetStage().GetConfig().GetConfig()
	if err := yaml.Unmarshal([]byte(raw), &hc); err != nil {
		return m.reject(fmt.Errorf("invalid Host Configuration: %w", err))
	}
	if err := yaml.Unmarshal([]byte(hostConfiguration), &expected); err != nil {
		return m.reject(fmt.Errorf("invalid fixture: %w", err))
	}
	if !matchesConfiguration(hc, expected) {
		return m.reject(fmt.Errorf("installer changed the Host Configuration: %s", raw))
	}
	m.mu.Lock()
	m.requests = append(m.requests, requestEvidence{Method: "Install", YAML: raw, Reboot: req.GetFinalize().GetReboot().GetHandling().String()})
	attempt := len(m.requests)
	idleChecks := m.idleChecks
	m.mu.Unlock()
	if attempt > 3 || (attempt > 1 && idleChecks != 1) {
		return m.reject(fmt.Errorf("unexpected retry sequence: attempt=%d idleChecks=%d", attempt, idleChecks))
	}
	m.calls <- attempt
	if err := m.started(stream); err != nil {
		return err
	}
	switch attempt {
	case 1:
		// An orderly stream ending without Completed is still an uncertain outcome.
		return nil
	case 2:
		return stream.Send(&v1.ServicingResponse{Response: &v1.ServicingResponse_Completed{Completed: &v1.Completed{
			Status: v1.StatusCode_STATUS_CODE_FAILURE,
			Error: &v1.TridentError{
				Kind: v1.TridentErrorKind_SERVICING_ERROR, Subkind: "installer-test",
				Message:      failureMarker + "\n\nContext:\n    nested cause\n    https://example.test/image?sig=" + secretMarker,
				ErrorMessage: "nested cause",
			},
		}}})
	default:
		return m.succeed(stream)
	}
}

// Compare every authored field while allowing defaults added by Rust serialization.
func matchesConfiguration(actual, expected any) bool {
	switch expected := expected.(type) {
	case map[string]any:
		fields, ok := actual.(map[string]any)
		if !ok {
			return false
		}
		for key, value := range expected {
			got, exists := fields[key]
			if !exists || !matchesConfiguration(got, value) {
				return false
			}
		}
		return true
	case []any:
		items, ok := actual.([]any)
		if !ok || len(items) != len(expected) {
			return false
		}
		for i, value := range expected {
			if !matchesConfiguration(items[i], value) {
				return false
			}
		}
		return true
	default:
		return reflect.DeepEqual(actual, expected)
	}
}

func (m *mockDaemon) StreamDisk(req *v1.StreamDiskRequest, stream grpc.ServerStreamingServer[v1.ServicingResponse]) error {
	expected := fmt.Sprintf("sha384:%x", sha512.Sum384([]byte(cosiMetadata)))
	if m.kind != streamFlow || req.GetImageUrl() != streamURL || req.GetImageHash() != expected ||
		req.GetReboot().GetHandling() != v1.RebootHandling_CALLER_HANDLES_REBOOT {
		return m.reject(fmt.Errorf("unexpected StreamDisk URL, metadata hash or reboot ownership"))
	}
	m.mu.Lock()
	m.requests = append(m.requests, requestEvidence{Method: "StreamDisk", URL: req.GetImageUrl(), Hash: req.GetImageHash(), Reboot: req.GetReboot().GetHandling().String()})
	attempt := len(m.requests)
	m.mu.Unlock()
	if attempt != 1 {
		return m.reject(fmt.Errorf("unexpected repeated StreamDisk"))
	}
	m.calls <- attempt
	if err := m.started(stream); err != nil {
		return err
	}
	return m.succeed(stream)
}

func (m *mockDaemon) GetServicingState(context.Context, *preview.GetServicingStateRequest) (*preview.GetServicingStateResponse, error) {
	m.mu.Lock()
	valid := m.kind == hostFlow && len(m.requests) == 1 && m.idleChecks == 0
	if valid {
		m.idleChecks++
	}
	m.mu.Unlock()
	if !valid {
		return nil, m.reject(fmt.Errorf("unexpected idle-state query"))
	}
	return &preview.GetServicingStateResponse{State: preview.ServicingState_NOT_PROVISIONED}, nil
}

func (m *mockDaemon) started(stream grpc.ServerStreamingServer[v1.ServicingResponse]) error {
	if err := stream.Send(&v1.ServicingResponse{Response: &v1.ServicingResponse_Started{Started: &v1.Started{}}}); err != nil {
		return err
	}
	return stream.Send(&v1.ServicingResponse{Response: &v1.ServicingResponse_Log{Log: &v1.Log{
		Level: v1.LogLevel_LOG_LEVEL_INFO, Message: logMarker + "\n    indented detail",
	}}})
}

func (m *mockDaemon) succeed(stream grpc.ServerStreamingServer[v1.ServicingResponse]) error {
	select {
	case <-stream.Context().Done():
		return stream.Context().Err()
	case <-m.release:
	}
	kind := v1.ServicingKind_SERVICING_KIND_CLEAN_INSTALL
	err := stream.Send(&v1.ServicingResponse{Response: &v1.ServicingResponse_Completed{Completed: &v1.Completed{
		Status: v1.StatusCode_STATUS_CODE_SUCCESS, RebootStatus: v1.RebootStatus_REBOOT_REQUIRED, ServicingKind: &kind,
	}}})
	if err == nil {
		close(m.completed)
	}
	return err
}

func (m *mockDaemon) finish() { m.releaseOnce.Do(func() { close(m.release) }) }

func (m *mockDaemon) waitCall(ctx context.Context, expected int) error {
	select {
	case <-ctx.Done():
		return ctx.Err()
	case err := <-m.errors:
		return err
	case call := <-m.calls:
		if call != expected {
			return fmt.Errorf("RPC attempt %d, expected %d", call, expected)
		}
		return nil
	}
}

func (m *mockDaemon) evidence() ([]requestEvidence, int, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	return append([]requestEvidence(nil), m.requests...), m.idleChecks, m.failure
}
