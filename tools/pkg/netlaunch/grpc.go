package netlaunch

import (
	"errors"
	"fmt"
	"io"

	"github.com/fatih/color"
	"github.com/microsoft/trident/proto/go/tridentpbv1"
	"github.com/sirupsen/logrus"
	log "github.com/sirupsen/logrus"
	"google.golang.org/grpc"
)

func handleServicingResponseStream(stream grpc.ServerStreamingClient[tridentpbv1.ServicingResponse]) error {
	for {
		resp, err := stream.Recv()
		if errors.Is(err, io.EOF) {
			log.Info("Install stream ended")
			break
		} else if err != nil {
			return fmt.Errorf("failed to receive installation response via gRPC: %w", err)
		}

		err = handleServicingResponse(resp)
		if err != nil {
			return fmt.Errorf("failed to handle installation response via gRPC: %w", err)
		}
	}

	return nil
}

var grpcHeader = color.New(color.FgGreen).SprintfFunc()("|GRPC|")

func handleServicingResponse(resp *tridentpbv1.ServicingResponse) (err error) {
	switch payload := resp.Response.(type) {
	case *tridentpbv1.ServicingResponse_Started:
		log.Infof("%s%s", grpcHeader, color.GreenString("[START]"))
	case *tridentpbv1.ServicingResponse_Log:
		logEntry := payload.Log

		outLevel := logrus.InfoLevel
		switch logEntry.Level {
		case tridentpbv1.LogLevel_LOG_LEVEL_TRACE:
			outLevel = logrus.TraceLevel
		case tridentpbv1.LogLevel_LOG_LEVEL_DEBUG:
			outLevel = logrus.DebugLevel
		case tridentpbv1.LogLevel_LOG_LEVEL_INFO:
			outLevel = logrus.InfoLevel
		case tridentpbv1.LogLevel_LOG_LEVEL_WARN:
			outLevel = logrus.WarnLevel
		case tridentpbv1.LogLevel_LOG_LEVEL_ERROR:
			outLevel = logrus.ErrorLevel
		}

		if outLevel <= log.DebugLevel {
			target := color.YellowString("[%s]", logEntry.Target)
			text := fmt.Sprintf("%s%s %s", grpcHeader, target, logEntry.Message)
			record := log.WithField("module", logEntry.Module)

			if logEntry.Location != nil {
				record = record.WithFields(log.Fields{
					"file": logEntry.Location.Path,
					"line": logEntry.Location.Line,
				})
			}

			record.Log(outLevel, text)
		}
	case *tridentpbv1.ServicingResponse_Completed:
		var errStr string
		level := logrus.InfoLevel
		if tridentError := payload.Completed.GetError(); tridentError != nil {
			level = logrus.ErrorLevel
			errStr = fmt.Sprintf("\n%s", tridentError.Message)
			err = fmt.Errorf("operation failed with error kind %s:%s: %s", tridentError.Kind, tridentError.Subkind, tridentError.Message)
		}

		log.StandardLogger().Log(level, fmt.Sprintf(
			"%s%s %s%s",
			grpcHeader,
			color.MagentaString("[STATUS]"),
			payload.Completed.Status.String(),
			errStr,
		))
	default:
		log.Warnf("Received unknown response type from Trident: %T", payload)
	}

	return
}
