package scenario

import (
	"context"
	"encoding/base64"
	"errors"
	"fmt"
	"io"
	"net"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/microsoft/trident/proto/go/tridentpbv1"
	"github.com/microsoft/trident/proto/go/tridentpbv1preview"
	"google.golang.org/grpc"

	"tridenttools/pkg/rcp/agent"
	rcpclient "tridenttools/pkg/rcp/client"
	"tridenttools/pkg/rcp/proxy"
	"tridenttools/pkg/rcp/tlscerts"
	"tridenttools/pkg/tridentgrpc"
)

type installTestServer struct {
	tridentpbv1preview.UnimplementedInstallServiceServer
	install   func(context.Context, string) *tridentpbv1.ServicingResponse
	calls     atomic.Int32
	stages    atomic.Int32
	finalizes atomic.Int32
}

func installCompletion() *tridentpbv1.ServicingResponse {
	return &tridentpbv1.ServicingResponse{Response: &tridentpbv1.ServicingResponse_Completed{
		Completed: &tridentpbv1.Completed{Status: tridentpbv1.StatusCode_STATUS_CODE_SUCCESS},
	}}
}

func (s *installTestServer) Install(req *tridentpbv1preview.InstallRequest, stream grpc.ServerStreamingServer[tridentpbv1.ServicingResponse]) error {
	s.calls.Add(1)
	result := s.install(stream.Context(), req.GetStage().GetConfig().GetConfig())
	if result == nil {
		return nil
	}
	return stream.Send(result)
}

func (s *installTestServer) InstallStage(_ *tridentpbv1preview.StageInstallRequest, stream grpc.ServerStreamingServer[tridentpbv1.ServicingResponse]) error {
	s.stages.Add(1)
	return stream.Send(installCompletion())
}

func (s *installTestServer) InstallFinalize(_ *tridentpbv1preview.FinalizeInstallRequest, stream grpc.ServerStreamingServer[tridentpbv1.ServicingResponse]) error {
	s.finalizes.Add(1)
	return stream.Send(installCompletion())
}

func connectInstallTestClient(t *testing.T, backend *installTestServer) tridentpbv1preview.InstallServiceClient {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	server := grpc.NewServer()
	tridentpbv1preview.RegisterInstallServiceServer(server, backend)
	socketPath := filepath.Join(t.TempDir(), "rpc.sock")
	local, err := net.Listen("unix", socketPath)
	if err != nil {
		t.Fatal(err)
	}
	go server.Serve(local)
	provider, cert, key, remote, err := tlscerts.NewEphemeralSession()
	if err != nil {
		t.Fatal(err)
	}
	listener, err := rcpclient.ListenAndAccept(ctx, provider, 0)
	if err != nil {
		t.Fatal(err)
	}
	data := &agent.RcpTlsClientData{
		ClientCert: base64.StdEncoding.EncodeToString(cert),
		ClientKey:  base64.StdEncoding.EncodeToString(key),
		ServerCert: base64.StdEncoding.EncodeToString(remote),
	}
	done := make(chan error, 1)
	go func() {
		done <- proxy.StartReverseConnectProxy(ctx, data, fmt.Sprintf("127.0.0.1:%d", listener.Port), socketPath, time.Millisecond)
	}()
	var conn net.Conn
	select {
	case conn = <-listener.ConnChan:
		if conn == nil {
			t.Fatal("RCP listener closed without a connection")
		}
	case <-ctx.Done():
		t.Fatal("RCP connection was not accepted")
	}
	client, err := tridentgrpc.NewTridentClientFromNetworkConnection(conn)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		client.Close()
		cancel()
		listener.Close()
		server.Stop()
		local.Close()
		select {
		case <-done:
		case <-time.After(time.Second):
			t.Error("RCP proxy did not exit on cancellation")
		}
	})
	return client.InstallServiceClient
}

func TestInstallRPCThroughReverseProxy(t *testing.T) {
	for _, mode := range []string{"success", "failure", "missing-status", "failed-status", "cancel", "deadline", "split", "retry", "unexpected-failure"} {
		t.Run(mode, func(t *testing.T) {
			backend := &installTestServer{}
			backend.install = func(ctx context.Context, config string) *tridentpbv1.ServicingResponse {
				if mode == "cancel" || mode == "deadline" {
					<-ctx.Done()
					return nil
				}
				if mode == "missing-status" {
					return nil
				}
				result := installCompletion()
				if mode == "failed-status" {
					result.GetCompleted().Status = tridentpbv1.StatusCode_STATUS_CODE_FAILURE
				}
				if mode == "failure" || mode == "unexpected-failure" || (mode == "retry" && backend.calls.Load() == 1) {
					message := "registry unavailable"
					if mode == "retry" {
						message = "hook fail-on-the-first-run failed"
					}
					result.GetCompleted().Status = tridentpbv1.StatusCode_STATUS_CODE_FAILURE
					result.GetCompleted().Error = &tridentpbv1.TridentError{
						Kind: tridentpbv1.TridentErrorKind_SERVICING_ERROR, Message: message,
					}
				}
				if mode == "retry" && backend.calls.Load() == 2 && strings.Contains(config, "fail-on-the-first-run") {
					t.Error("Storm retried without removing the one-shot failure hook")
				}
				return result
			}
			client := connectInstallTestClient(t, backend)
			timeout := time.Second
			if mode == "deadline" {
				timeout = 200 * time.Millisecond
			}
			ctx, cancel := context.WithTimeout(context.Background(), timeout)
			if mode == "cancel" {
				cancel()
			}
			defer cancel()
			var retries uint
			if mode == "retry" || mode == "unexpected-failure" {
				retries = 1
			}
			config := "scripts:\n  postConfigure:\n    - name: fail-on-the-first-run\n      content: exit 1\n"
			err := installRPC(ctx, client, config, mode == "split", retries)
			switch mode {
			case "success", "split", "retry":
				if err != nil {
					t.Fatal(err)
				}
				if mode == "split" && (backend.stages.Load() != 1 || backend.finalizes.Load() != 1 || backend.calls.Load() != 0) {
					t.Fatal("split install did not use separate stage/finalize RPCs")
				}
				if mode == "retry" && backend.calls.Load() != 2 {
					t.Fatal("explicit first-run failure was not retried")
				}
			case "cancel":
				if !errors.Is(err, context.Canceled) {
					t.Fatalf("cancellation lost: %v", err)
				}
			case "deadline":
				if !errors.Is(err, context.DeadlineExceeded) {
					t.Fatalf("in-flight deadline lost: %v", err)
				}
				if backend.calls.Load() != 1 {
					t.Fatal("deadline expired before the server entered the install call")
				}
			case "missing-status":
				if !errors.Is(err, io.ErrUnexpectedEOF) {
					t.Fatalf("missing final status accepted: %v", err)
				}
			case "failed-status":
				if err == nil {
					t.Fatal("failure without error details accepted")
				}
			default:
				var remote *remoteInstallError
				if !errors.As(err, &remote) || !strings.Contains(err.Error(), "registry unavailable") {
					t.Fatalf("original installation failure lost: %v", err)
				}
				if backend.calls.Load() != 1 {
					t.Fatal("unexpected install failure was retried")
				}
			}
		})
	}
}
