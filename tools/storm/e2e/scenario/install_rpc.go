package scenario

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"strings"
	"time"

	"github.com/microsoft/trident/proto/go/tridentpbv1"
	"github.com/microsoft/trident/proto/go/tridentpbv1preview"
	log "github.com/sirupsen/logrus"

	"tridenttools/pkg/hostconfig"
	"tridenttools/pkg/tridentgrpc"
	"tridenttools/storm/utils/trident"
)

const installMemoryLimitBytes = 200 * 1024 * 1024

type remoteInstallError struct{ detail *tridentpbv1.TridentError }

func (e *remoteInstallError) Error() string {
	return fmt.Sprintf("install failed (%s/%s): %s", e.detail.Kind, e.detail.Subkind, e.detail.Message)
}

func (s *TridentE2EScenario) installOverRCP(ctx context.Context, conn net.Conn, config string) error {
	client, err := tridentgrpc.NewTridentClientFromNetworkConnection(conn)
	if err != nil {
		return err
	}
	defer client.Close()
	err = installRPC(ctx, client.InstallServiceClient, config, s.configName() == "split", s.configParams.MaxExpectedFailures)
	if err != nil {
		var remote *remoteInstallError
		if !s.hasRollbackIntent() || !errors.As(err, &remote) || remote.detail.Kind != tridentpbv1.TridentErrorKind_HEALTH_CHECKS_ERROR {
			return err
		}
		log.Infof("Expected installation health-check failure: %v", err)
	}
	if s.configName() == "rerun" {
		current, err := s.config.ToYaml()
		if err != nil {
			return err
		}
		updated, err := removeFirstInstallFailure(string(current))
		if err != nil {
			return err
		}
		s.config, err = hostconfig.NewHostConfigFromYaml([]byte(updated))
		if err != nil {
			return err
		}
	}
	// Keep netlaunch's HTTP log/tracestream endpoints alive through first boot.
	if err := s.populateSshClient(ctx); err != nil {
		return fmt.Errorf("wait for installed host: %w", err)
	}
	sshClient := s.sshClient
	stop := context.AfterFunc(ctx, func() { sshClient.Close() })
	defer stop()
	return trident.CheckTridentService(s.sshClient, s.runtime, 2*time.Minute, !s.hasRollbackIntent())
}

func installRPC(ctx context.Context, client tridentpbv1preview.InstallServiceClient, config string, split bool, expectedFailures uint) error {
	stage := &tridentpbv1preview.StageInstallRequest{Config: &tridentpbv1.HostConfiguration{Config: config}}
	finalize := &tridentpbv1preview.FinalizeInstallRequest{
		Reboot: &tridentpbv1.RebootManagement{Handling: tridentpbv1.RebootHandling_TRIDENT_HANDLES_REBOOT},
	}
	for attempt := uint(0); ; attempt++ {
		callCtx, cancel := context.WithCancel(ctx)
		var err error
		if split {
			stream, startErr := client.InstallStage(callCtx, stage)
			err = startErr
			if err == nil {
				err = receiveInstallResult(stream)
			}
			if err == nil {
				stream, err = client.InstallFinalize(callCtx, finalize)
				if err == nil {
					err = receiveInstallResult(stream)
				}
			}
		} else {
			stream, startErr := client.Install(callCtx, &tridentpbv1preview.InstallRequest{Stage: stage, Finalize: finalize})
			err = startErr
			if err == nil {
				err = receiveInstallResult(stream)
			}
		}
		cancel()
		if ctx.Err() != nil {
			return errors.Join(err, ctx.Err())
		}
		if err == nil {
			if attempt < expectedFailures {
				return fmt.Errorf("install succeeded before the configured first-run failure was exercised")
			}
			return nil
		}
		var remote *remoteInstallError
		if attempt >= expectedFailures || !errors.As(err, &remote) || !strings.Contains(remote.detail.Message, "fail-on-the-first-run") {
			return err
		}
		log.Infof("Retrying the explicitly configured install failure (%d/%d): %v", attempt+1, expectedFailures, err)
		updated, updateErr := removeFirstInstallFailure(stage.Config.Config)
		if updateErr != nil {
			return updateErr
		}
		stage.Config.Config = updated
	}
}

func removeFirstInstallFailure(config string) (string, error) {
	hc, err := hostconfig.NewHostConfigFromYaml([]byte(config))
	if err != nil {
		return "", err
	}
	hooks, ok := hc.Search("scripts", "postConfigure").Data().([]interface{})
	if !ok {
		return "", fmt.Errorf("retry configuration has no postConfigure hooks")
	}
	retained := make([]interface{}, 0, len(hooks))
	found := false
	for _, hook := range hooks {
		data, ok := hook.(map[string]interface{})
		if ok && data["name"] == "fail-on-the-first-run" {
			found = true
			continue
		}
		retained = append(retained, hook)
	}
	if !found {
		return "", fmt.Errorf("retry configuration has no fail-on-the-first-run hook")
	}
	if _, err := hc.Set(retained, "scripts", "postConfigure"); err != nil {
		return "", err
	}
	data, err := hc.ToYaml()
	return string(data), err
}

type installResponseStream interface {
	Recv() (*tridentpbv1.ServicingResponse, error)
}

func receiveInstallResult(stream installResponseStream) error {
	for {
		response, err := stream.Recv()
		if errors.Is(err, io.EOF) {
			return fmt.Errorf("install stream ended without a final status: %w", io.ErrUnexpectedEOF)
		}
		if err != nil {
			return fmt.Errorf("receive install response: %w", err)
		}
		if entry := response.GetLog(); entry != nil {
			log.WithField("module", entry.Module).Info(entry.Message)
		}
		if result := response.GetCompleted(); result != nil {
			if result.Error != nil {
				return &remoteInstallError{detail: result.Error}
			}
			if result.Status != tridentpbv1.StatusCode_STATUS_CODE_SUCCESS {
				return fmt.Errorf("install returned unsuccessful status %s without error details", result.Status)
			}
			return nil
		}
	}
}
