package installer

import (
	"context"
	"crypto/sha512"
	"fmt"
	"io"
	"net"
	"strings"
	"testing"
	"time"

	v1 "github.com/microsoft/trident/proto/go/tridentpbv1"
	preview "github.com/microsoft/trident/proto/go/tridentpbv1preview"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/status"
)

func mockClient(t *testing.T, kind flow) (*grpc.ClientConn, *mockDaemon) {
	t.Helper()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	mock := newMock(kind)
	server := grpc.NewServer()
	mock.register(server)
	go func() { _ = server.Serve(listener) }()
	t.Cleanup(server.Stop)
	client, err := grpc.NewClient(listener.Addr().String(), grpc.WithTransportCredentials(insecure.NewCredentials()))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = client.Close() })
	return client, mock
}

func installRequest() *preview.InstallRequest {
	return &preview.InstallRequest{
		Stage:    &preview.StageInstallRequest{Config: &v1.HostConfiguration{Config: hostConfiguration}},
		Finalize: &preview.FinalizeInstallRequest{Reboot: &v1.RebootManagement{Handling: v1.RebootHandling_CALLER_HANDLES_REBOOT}},
	}
}

func TestMockInstallContract(t *testing.T) {
	client, mock := mockClient(t, hostFlow)
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	install := preview.NewInstallServiceClient(client)
	for attempt := 1; attempt <= 3; attempt++ {
		if attempt == 2 {
			response, err := preview.NewStatusServiceClient(client).GetServicingState(ctx, &preview.GetServicingStateRequest{})
			if err != nil || response.GetState() != preview.ServicingState_NOT_PROVISIONED {
				t.Fatalf("idle response=%v err=%v", response, err)
			}
		}
		if attempt == 3 {
			mock.finish()
		}
		stream, err := install.Install(ctx, installRequest())
		if err != nil {
			t.Fatal(err)
		}
		var completion *v1.Completed
		for {
			response, err := stream.Recv()
			if err == io.EOF {
				break
			}
			if err != nil {
				t.Fatal(err)
			}
			if response.GetCompleted() != nil {
				completion = response.GetCompleted()
			}
		}
		switch attempt {
		case 1:
			if completion != nil {
				t.Fatal("disconnect must not claim completion")
			}
		case 2:
			if completion.GetStatus() != v1.StatusCode_STATUS_CODE_FAILURE {
				t.Fatalf("completion=%v", completion)
			}
		case 3:
			if completion.GetStatus() != v1.StatusCode_STATUS_CODE_SUCCESS || completion.GetRebootStatus() != v1.RebootStatus_REBOOT_REQUIRED {
				t.Fatalf("completion=%v", completion)
			}
		}
	}
	requests, idle, err := mock.evidence()
	if len(requests) != 3 || idle != 1 || err != nil {
		t.Fatalf("requests=%v idle=%d err=%v", requests, idle, err)
	}
}

func TestMockRejectsChangedInputs(t *testing.T) {
	for _, test := range []struct {
		name   string
		change func(*preview.InstallRequest)
	}{
		{"reboot", func(req *preview.InstallRequest) {
			req.Finalize.Reboot.Handling = v1.RebootHandling_TRIDENT_HANDLES_REBOOT
		}},
		{"configuration", func(req *preview.InstallRequest) { req.Stage.Config.Config = "image: {}" }},
		{"disk layout", func(req *preview.InstallRequest) {
			req.Stage.Config.Config = strings.Replace(hostConfiguration, "size: 1G", "size: 2G", 1)
		}},
		{"missing stage", func(req *preview.InstallRequest) { req.Stage = nil }},
	} {
		t.Run(test.name, func(t *testing.T) {
			client, mock := mockClient(t, hostFlow)
			ctx, cancel := context.WithTimeout(context.Background(), time.Second)
			defer cancel()
			req := installRequest()
			test.change(req)
			stream, err := preview.NewInstallServiceClient(client).Install(ctx, req)
			if err == nil {
				_, err = stream.Recv()
			}
			if status.Code(err) != codes.InvalidArgument {
				t.Fatalf("expected rejection, got %v", err)
			}
			if _, _, err := mock.evidence(); err == nil {
				t.Fatal("invalid request must fail the scenario")
			}
		})
	}
}

func TestMockStreamDiskContract(t *testing.T) {
	for _, valid := range []bool{false, true} {
		t.Run(fmt.Sprint(valid), func(t *testing.T) {
			client, mock := mockClient(t, streamFlow)
			mock.finish()
			ctx, cancel := context.WithTimeout(context.Background(), time.Second)
			defer cancel()
			hash := fmt.Sprintf("sha384:%x", sha512.Sum384([]byte(cosiMetadata)))
			if !valid {
				hash = "ignored"
			}
			stream, err := v1.NewStreamingServiceClient(client).StreamDisk(ctx, &v1.StreamDiskRequest{
				ImageUrl: streamURL, ImageHash: &hash,
				Reboot: &v1.RebootManagement{Handling: v1.RebootHandling_CALLER_HANDLES_REBOOT},
			})
			if err != nil {
				t.Fatal(err)
			}
			var completion *v1.Completed
			for {
				response, recvErr := stream.Recv()
				if recvErr == io.EOF {
					break
				}
				if recvErr != nil {
					if !valid && status.Code(recvErr) == codes.InvalidArgument {
						return
					}
					t.Fatal(recvErr)
				}
				completion = response.GetCompleted()
			}
			if !valid || completion.GetStatus() != v1.StatusCode_STATUS_CODE_SUCCESS {
				t.Fatalf("completion=%v valid=%v", completion, valid)
			}
		})
	}
}
