package netlaunch

import (
	"bytes"
	"context"
	"fmt"
	"net"
	"net/http"
	"os"
	"strings"
	"sync"
	"time"

	"github.com/bmc-toolbox/bmclib/v2"
	"github.com/google/uuid"
	"github.com/microsoft/trident/proto/go/tridentpbv1"
	"github.com/microsoft/trident/proto/go/tridentpbv1preview"
	log "github.com/sirupsen/logrus"
	"github.com/stmcginnis/gofish/redfish"
	"gopkg.in/yaml.v2"

	"tridenttools/pkg/isopatcher"
	"tridenttools/pkg/netfinder"
	"tridenttools/pkg/phonehome"
	rcpagent "tridenttools/pkg/rcp/agent"
	rcpclient "tridenttools/pkg/rcp/client"
	"tridenttools/pkg/rcp/tlscerts"
	"tridenttools/pkg/tridentgrpc"
	stormutils "tridenttools/storm/utils"
)

const netlaunchShutdownTimeout = 5 * time.Second

func isoHandler(iso []byte, isoLogFunc func(string)) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		isoLogFunc(r.RemoteAddr)
		http.ServeContent(w, r, "provision.iso", time.Now(), bytes.NewReader(iso))
	}
}

func RunNetlaunch(ctx context.Context, config *NetLaunchConfig) error {
	// Read the ISO
	iso, err := os.ReadFile(config.IsoPath)
	if err != nil {
		return fmt.Errorf("failed to read ISO file '%s': %w", config.IsoPath, err)
	}

	localListenAddress := fmt.Sprintf(":%d", config.ListenPort)
	listen, err := net.Listen("tcp4", localListenAddress)
	if err != nil {
		return fmt.Errorf("failed to open port listening on '%s': %v", localListenAddress, err)
	}
	defer listen.Close()

	// Find the port we're listening on
	var announcePort string
	if config.Netlaunch.AnnouncePort != nil {
		announcePort = fmt.Sprintf("%d", *config.Netlaunch.AnnouncePort)
	} else {
		announcePort = strings.Split(listen.Addr().String(), ":")[1]
	}

	// When enabled, set up RCP listener.
	var rcpListener *rcpclient.RcpListener
	// RCP TLS certificates for this specific test session. Generated fresh
	// below (not embedded in the binary) so no two test sessions -- or two
	// different builds -- ever share the same key material. See
	// tlscerts.NewEphemeralSession for details.
	var rcpClientCertPEM, rcpClientKeyPEM, rcpServerCertPEM []byte
	if config.Rcp != nil && config.Rcp.GrpcMode {
		port := uint16(0)
		if config.Rcp.ListenPort != nil {
			port = *config.Rcp.ListenPort
		}

		var serverProvider tlscerts.CertProvider
		serverProvider, rcpClientCertPEM, rcpClientKeyPEM, rcpServerCertPEM, err = tlscerts.NewEphemeralSession()
		if err != nil {
			return fmt.Errorf("failed to generate ephemeral RCP TLS session: %w", err)
		}

		rcpListener, err = rcpclient.ListenAndAccept(ctx, serverProvider, port)
		if err != nil {
			return fmt.Errorf("failed to start RCP listener: %w", err)
		}
		defer rcpListener.Close()
		log.WithField("port", rcpListener.Port).Info("RCP listener started")
	}

	// Do we expect Trident to reach back? If so we need to listen to it.
	// If we have a specified port, we assume that the intent is that Trident will reach back.
	enable_phonehome_listening := config.ListenPort != 0

	result := make(chan phonehome.PhoneHomeResult, 1)
	mux := http.NewServeMux()
	server := &http.Server{Handler: mux}

	// Create the final address that will be announced to the BMC and Trident.
	var announceIp string
	if config.Netlaunch.AnnounceIp != nil {
		// If an IP is specified, use it.
		announceIp = *config.Netlaunch.AnnounceIp
	} else if config.Netlaunch.Bmc != nil && config.Netlaunch.Bmc.Ip != "" {
		// Otherwise, try to be clever...
		// We need to find the IP of the local interface that can reach the BMC.
		log.Warn("No announce IP specified. Attempting to find local IP to announce based on BMC IP.")
		announceIp, err = netfinder.FindLocalIpForTargetIp(config.Netlaunch.Bmc.Ip)
		if err != nil {
			return fmt.Errorf("failed to find local IP for BMC: %w", err)
		}
	} else {
		// If we have no BMC, find the default outbound IP.
		log.Warn("No announce IP specified. Attempting to find default outbound IP to announce.")
		announceIp, err = netfinder.FindDefaultOutboundIp()
		if err != nil {
			return fmt.Errorf("failed to find default outbound IP: %w", err)
		}
	}

	announceAddress := fmt.Sprintf("%s:%s", announceIp, announcePort)
	log.WithField("address", announceAddress).Info("Announcing address")

	// A flag to record if we've already logged the ISO being fetched by the
	// BMC. We only want to log this once.
	var isoFetcheLog sync.Once
	var isoLogFunc = func(address string) {
		isoFetcheLog.Do(func() {
			log.WithField("address", address).Info("BMC has requested the ISO!")
		})
	}

	// Create a context that we can use to terminate the phonehome listening
	terminateCtx, terminateFunc := context.WithCancel(ctx)
	defer terminateFunc()

	var finalHostConfigurationYaml string

	// If we have a Trident config file, we need to patch it into the ISO.
	if len(config.HostConfigFile) != 0 {
		log.Info("Using Trident config file: ", config.HostConfigFile)
		tridentConfigContents, err := os.ReadFile(config.HostConfigFile)
		if err != nil {
			return fmt.Errorf("failed to read Trident config: %w", err)
		}

		// Replace NETLAUNCH_HOST_ADDRESS with the address of the netlaunch server
		tridentConfigContentsStr := strings.ReplaceAll(string(tridentConfigContents), "NETLAUNCH_HOST_ADDRESS", announceAddress)

		trident := make(map[string]interface{})
		err = yaml.UnmarshalStrict([]byte(tridentConfigContentsStr), &trident)
		if err != nil {
			return fmt.Errorf("failed to unmarshal Trident config: %w", err)
		}

		logstreamAddress := fmt.Sprintf("http://%s/logstream", announceAddress)

		// Add phonehome & logstream config ONLY when NOT in gRPC RCP mode
		if _, ok := trident["trident"]; !ok {
			trident["trident"] = make(map[interface{}]interface{})
		}
		trident["trident"].(map[interface{}]interface{})["logstream"] = logstreamAddress
		if !config.IsGrpcMode() {
			trident["trident"].(map[interface{}]interface{})["phonehome"] = fmt.Sprintf("http://%s/phonehome", announceAddress)
		}

		// Patch the ISO Host Configuration file unless this is a stream-image test, where
		// the Host Configuration file is not expected to be present.
		if config.Rcp == nil || !config.Rcp.UseStreamImage {
			tridentConfig, err := yaml.Marshal(trident)
			if err != nil {
				return fmt.Errorf("failed to marshal Trident config: %w", err)
			}

			// Store the modified trident config for later use
			finalHostConfigurationYaml = string(tridentConfig)

			err = isopatcher.PatchFile(iso, "/etc/trident/config.yaml", tridentConfig)
			if err != nil {
				return fmt.Errorf("failed to patch Trident config into ISO: %w", err)
			}
		}

		if config.Rcp != nil {
			var extraRcpAgentFiles []rcpAgentFileDownload
			if config.Rcp.UseStreamImage {
				overrideFile, err := makeStreamImageOverrideFileDownload(trident, logstreamAddress)
				if err != nil {
					return fmt.Errorf("failed to create stream image override file download: %w", err)
				}

				extraRcpAgentFiles = append(extraRcpAgentFiles, overrideFile)
			}
			// Populate RCP agent config into the ISO. This handles both CLI and
			// GRPC modes, where rcpListener == nil and rcpListener != nil
			// respectively.
			err = injectRcpAgentConfig(mux, announceIp, announceAddress, iso, rcpListener, *config.Rcp, rcpClientCertPEM, rcpClientKeyPEM, rcpServerCertPEM, extraRcpAgentFiles...)
			if err != nil {
				return fmt.Errorf("failed to inject RCP agent config into ISO: %w", err)
			}
		}

		if config.Iso.PreTridentScript != nil {
			log.Info("Patching in pre-trident script!")
			err = isopatcher.PatchFile(iso, "/trident_cdrom/pre-trident-script.sh", []byte(*config.Iso.PreTridentScript))
			if err != nil {
				return fmt.Errorf("failed to patch pre-trident script into ISO: %w", err)
			}
		}

		if config.Iso.ServiceOverride != nil {
			log.Info("Patching Trident service override!")
			err = isopatcher.PatchFile(iso, "/trident_cdrom/trident-override.conf", []byte(*config.Iso.ServiceOverride))
			if err != nil {
				return fmt.Errorf("failed to patch service override into ISO: %w", err)
			}
		}

		mux.HandleFunc("/provision.iso", isoHandler(iso, isoLogFunc))

		// We injected the phonehome & logstream config, so we're expecting Trident to reach back
		enable_phonehome_listening = true
	} else {
		// Otherwise, serve the iso as-is
		mux.HandleFunc("/provision.iso", isoHandler(iso, isoLogFunc))
	}

	// If we're expecting Trident to reach back, we need to listen for it.
	if enable_phonehome_listening {
		// Set up listening for phonehome
		phonehome.SetupPhoneHomeServer(mux, result, config.RemoteAddressFile)

		// Set up listening for logstream
		logstreamFull, err := phonehome.SetupLogstream(mux, config.LogstreamFile)
		if err != nil {
			return fmt.Errorf("failed to setup logstream: %w", err)
		}
		defer logstreamFull.Close()

		// Set up listening for tracestream
		traceFile, err := phonehome.SetupTraceStream(mux, config.TracestreamFile)
		if err != nil {
			return fmt.Errorf("failed to setup tracestream: %w", err)
		}
		if traceFile != nil {
			defer traceFile.Close()
		}

	}

	if len(config.ServeDirectory) != 0 {
		mux.Handle("/files/", http.StripPrefix("/files/", http.FileServer(http.Dir(config.ServeDirectory))))
	}

	// Start the HTTP server
	go server.Serve(listen)
	defer func() {
		shutdownCtx, cancel := context.WithTimeout(context.Background(), netlaunchShutdownTimeout)
		defer cancel()
		if err := server.Shutdown(shutdownCtx); err != nil {
			log.WithError(err).Warn("Closing netlaunch HTTP server after shutdown timeout")
			server.Close()
		}
	}()
	log.WithField("address", listen.Addr().String()).Info("Listening...")
	iso_location := fmt.Sprintf("http://%s/provision.iso", announceAddress)

	// Validate that if file at signingCert exists, it can be read
	if config.CertificateFile != "" {
		file, err := os.Open(config.CertificateFile)
		if err != nil {
			return fmt.Errorf("failed to open signing certificate '%s' for reading: %v", config.CertificateFile, err)
		}
		file.Close()
	}

	if config.Netlaunch.LocalVmUuid != nil {
		err := startLocalVm(*config.Netlaunch.LocalVmUuid, iso_location, config.EnableSecureBoot, config.CertificateFile)
		if err != nil {
			return err
		}
	} else {
		if config.Netlaunch.Bmc != nil && config.Netlaunch.Bmc.SerialOverSsh != nil {
			serial, err := config.Netlaunch.Bmc.ListenForSerialOutput(ctx)
			if err != nil {
				return fmt.Errorf("failed to open serial over SSH session: %w", err)
			}
			defer serial.Close()
		}
		// Deploy ISO to BMC

		// Default to port 443
		port := "443"
		if config.Netlaunch.Bmc.Port != nil {
			port = *config.Netlaunch.Bmc.Port
		}

		client := bmclib.NewClient(
			config.Netlaunch.Bmc.Ip,
			config.Netlaunch.Bmc.Username,
			config.Netlaunch.Bmc.Password,
			bmclib.WithRedfishPort(port),
		)

		bmcCtx, cancel := context.WithTimeout(ctx, 5*time.Minute)
		defer cancel()

		log.Info("Connecting to BMC")
		client.Registry.Drivers = client.Registry.For("gofish")
		if err := client.Open(bmcCtx); err != nil {
			return fmt.Errorf("failed to open connection to BMC: %w", err)
		}

		log.Info("Shutting down machine")
		if _, err = client.SetPowerState(bmcCtx, "off"); err != nil {
			return fmt.Errorf("failed to turn off machine: %w", err)
		}

		log.WithField("url", iso_location).Info("Setting virtual media to ISO")
		if _, err = client.SetVirtualMedia(bmcCtx, string(redfish.CDMediaType), iso_location); err != nil {
			return fmt.Errorf("failed to set virtual media: %w", err)
		}

		log.Info("Setting boot media")
		if _, err = client.SetBootDevice(bmcCtx, "cdrom", false, true); err != nil {
			return fmt.Errorf("failed to set boot media: %w", err)
		}

		log.Info("Turning on machine")
		if _, err = client.SetPowerState(bmcCtx, "on"); err != nil {
			return fmt.Errorf("failed to turn on machine: %w", err)
		}
	}

	log.Info("ISO deployed!")

	if len(config.HostConfigFile) != 0 {
		log.Info("Waiting for phone home...")
	}

	if rcpListener != nil {
		log.Info("Waiting for RCP connection...")
		select {
		case <-ctx.Done():
			return ctx.Err()
		case conn, ok := <-rcpListener.ConnChan:
			if !ok {
				return fmt.Errorf("RCP listener channel closed")
			}

			log.Infof("Accepted RCP connection from %s", conn.RemoteAddr())
			installCtx, installCancel := context.WithTimeout(ctx, time.Minute*10)
			defer installCancel()

			defer conn.Close()
			install := config.InstallHandler
			if install == nil {
				install = doGrpcInstall
			}
			if err := install(installCtx, conn, finalHostConfigurationYaml); err != nil {
				return fmt.Errorf("gRPC installation failed: %w", err)
			}
		}
	} else {
		// Wait for something to happen
		exitError := phonehome.ListenLoop(terminateCtx, result, config.WaitForProvisioning, config.MaxPhonehomeFailures)

		err = server.Shutdown(ctx)
		if err != nil {
			log.WithError(err).Errorln("failed to shutdown server")
		}

		if exitError != nil {
			log.WithError(exitError).Errorln("phonehome returned an error")
			return exitError
		}
	}

	return nil
}

func startLocalVm(localVmUuidStr string, isoLocation string, secureBoot bool, signingCert string) error {
	log.Info("Using local VM")

	// TODO: Parse the UUID directly when reading the config file
	vmUuid, err := uuid.Parse(localVmUuidStr)
	if err != nil {
		return fmt.Errorf("failed to parse LocalVmUuid as UUID: %w", err)
	}

	vm, err := stormutils.InitializeVm(vmUuid)
	if err != nil {
		return fmt.Errorf("failed to initialize VM: %w", err)
	}
	defer vm.Disconnect()

	if err = vm.SetFirmwareVars(isoLocation, secureBoot, signingCert); err != nil {
		return fmt.Errorf("failed to set UEFI variables: %w", err)
	}

	if err = vm.Start(); err != nil {
		return fmt.Errorf("failed to start VM: %w", err)
	}

	return nil
}

func injectRcpAgentConfig(
	mux *http.ServeMux,
	announceIp string,
	announceHttpAddress string,
	iso []byte,
	rcpListener *rcpclient.RcpListener,
	localRcpConf RcpConfiguration,
	rcpClientCertPEM []byte,
	rcpClientKeyPEM []byte,
	rcpServerCertPEM []byte,
	extraFiles ...rcpAgentFileDownload,
) error {
	// Create an empty RcpAgentConfiguration
	rcpAgentConfBuilder := newRcpAgentConfigBuilder(mux, announceIp, announceHttpAddress, rcpListener, rcpClientCertPEM, rcpClientKeyPEM, rcpServerCertPEM)

	if err := registerNamedRcpFile(rcpAgentConfBuilder, "trident", "/usr/bin/trident", localRcpConf.LocalTridentPath); err != nil {
		return err
	}
	if err := registerNamedRcpFile(rcpAgentConfBuilder, "launcher", "/usr/bin/launcher", localRcpConf.LocalLauncherPath); err != nil {
		return err
	}
	if localRcpConf.GrpcMode {
		service := "tridentd.service"
		if localRcpConf.ContainerImagePath != "" {
			service = "trident-container-daemon.service"
			info, err := os.Stat(localRcpConf.ContainerImagePath)
			if err != nil {
				return fmt.Errorf("read RCP container image: %w", err)
			}
			if !info.Mode().IsRegular() {
				return fmt.Errorf("RCP container image is not a regular file")
			}
			urlPath := "/rcp-container-" + uuid.NewString()
			mux.HandleFunc(urlPath, func(w http.ResponseWriter, r *http.Request) {
				http.ServeFile(w, r, localRcpConf.ContainerImagePath)
			})
			rcpAgentConfBuilder.rcpConf.AdditionalFiles = append(rcpAgentConfBuilder.rcpConf.AdditionalFiles, rcpagent.RcpAdditionalFile{
				DownloadUrl: "http://" + announceHttpAddress + urlPath,
				Destination: "/var/lib/trident/trident-container.tar.gz",
				Mode:        0644,
			})
		}
		rcpAgentConfBuilder.rcpConf.ServerService = service
		if localRcpConf.MemoryLimitBytes != 0 {
			rcpAgentConfBuilder.registerRcpFile(newRcpAgentFileDownload(
				"daemon-memory-limit",
				"/etc/systemd/system/"+service+".d/memory.conf",
				0644,
				[]byte(fmt.Sprintf("[Service]\nMemoryMax=%d\n", localRcpConf.MemoryLimitBytes)),
			))
		}
	}

	for _, extraFile := range extraFiles {
		rcpAgentConfBuilder.registerRcpFile(extraFile)
	}

	encoded, err := yaml.Marshal(rcpAgentConfBuilder.build())
	if err != nil {
		return fmt.Errorf("failed to marshal RCP agent config to YAML: %w", err)
	}

	err = isopatcher.PatchFile(iso, "/trident_cdrom/rcp-agent.yaml", encoded)
	if err != nil {
		return fmt.Errorf("failed to patch RCP agent config into ISO: %w", err)
	}

	return nil
}

func registerNamedRcpFile(builder *rcpAgentConfigBuilder, name string, remotePath string, localPath *string) error {
	if localPath == nil {
		return nil
	}
	data, err := os.ReadFile(*localPath)
	if err != nil {
		return fmt.Errorf("failed to read local %s binary from '%s': %w", name, *localPath, err)
	}
	builder.registerRcpFile(newRcpAgentFileDownload(name, remotePath, 0755, data))
	return nil
}

func doGrpcInstall(ctx context.Context, conn net.Conn, hostConfiguration string) error {
	tridentClient, err := tridentgrpc.NewTridentClientFromNetworkConnection(conn)
	if err != nil {
		return fmt.Errorf("failed to create Trident gRPC client from RCP connection: %w", err)
	}
	defer tridentClient.Close()

	stream, err := tridentClient.Install(ctx, &tridentpbv1preview.InstallRequest{
		Stage: &tridentpbv1preview.StageInstallRequest{
			Config: &tridentpbv1.HostConfiguration{
				Config: hostConfiguration,
			},
		},
		Finalize: &tridentpbv1preview.FinalizeInstallRequest{
			Reboot: &tridentpbv1.RebootManagement{
				Handling: tridentpbv1.RebootHandling_TRIDENT_HANDLES_REBOOT,
			},
		},
	})
	if err != nil {
		return fmt.Errorf("failed to start installation via gRPC: %w", err)
	}

	err = handleServicingResponseStream(stream)
	if err != nil {
		return fmt.Errorf("error during installation via gRPC: %w", err)
	}

	return nil
}
