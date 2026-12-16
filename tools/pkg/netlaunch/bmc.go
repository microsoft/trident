package netlaunch

import (
	"net/http"
	"strings"

	"github.com/bmc-toolbox/bmclib/v2"
	bmcredfish "github.com/bmc-toolbox/bmclib/v2/providers/redfish"
	"github.com/go-logr/logr"
	"github.com/jacobweinstock/registrar"
)

type redfishActionTransport struct {
	http.RoundTripper
}

func (t redfishActionTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	if req.Method == http.MethodPost &&
		strings.HasPrefix(req.URL.Path, "/redfish/v1/") &&
		strings.Contains(req.URL.Path, "/Actions/") &&
		req.Header.Get("If-Match") != "" {
		// Gofish attaches the parent resource's ETag to a different action URI.
		req = req.Clone(req.Context())
		req.Header.Del("If-Match")
	}

	return t.RoundTripper.RoundTrip(req)
}

func newBMCClient(host, username, password, port string) *bmclib.Client {
	driver := bmcredfish.New(
		host, username, password, logr.Discard(),
		bmcredfish.WithPort(port),
		func(config *bmcredfish.Config) {
			config.HttpClient.Transport = redfishActionTransport{
				RoundTripper: config.HttpClient.Transport,
			}
		},
	)

	registry := registrar.NewRegistry()
	registry.Register(
		bmcredfish.ProviderName,
		bmcredfish.ProviderProtocol,
		bmcredfish.Features,
		nil,
		driver,
	)

	return bmclib.NewClient(
		host, username, password,
		bmclib.WithRegistry(registry),
	)
}
