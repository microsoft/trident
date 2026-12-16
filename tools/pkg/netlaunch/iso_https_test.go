package netlaunch

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/spf13/viper"

	"tridenttools/pkg/bmc"
)

func TestISOHTTPSReads(t *testing.T) {
	cert, err := isoHTTPSCertificate(ISOHTTPSConfig{SelfSigned: true}, "127.0.0.1")
	if err != nil {
		t.Fatal(err)
	}
	keyDER, err := x509.MarshalPKCS8PrivateKey(cert.PrivateKey)
	if err != nil {
		t.Fatal(err)
	}
	dir := t.TempDir()
	config := ISOHTTPSConfig{
		CertFile: filepath.Join(dir, "server.crt"),
		KeyFile:  filepath.Join(dir, "server.key"),
	}
	for path, data := range map[string][]byte{
		config.CertFile: pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: cert.Certificate[0]}),
		config.KeyFile:  pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: keyDER}),
	} {
		if err := os.WriteFile(path, data, 0600); err != nil {
			t.Fatal(err)
		}
	}
	leaf, err := x509.ParseCertificate(cert.Certificate[0])
	if err != nil {
		t.Fatal(err)
	}
	roots := x509.NewCertPool()
	roots.AddCert(leaf)
	transport := &http.Transport{TLSClientConfig: &tls.Config{RootCAs: roots}}
	defer transport.CloseIdleConnections()
	client := &http.Client{Transport: transport, Timeout: 5 * time.Second}
	isoURL, closeHTTPS, err := startISOHTTPS(config, "127.0.0.1", []byte("patched-iso-image"), func(string) {})
	if err != nil {
		t.Fatal(err)
	}
	defer closeHTTPS()

	for _, tc := range []struct {
		name       string
		method     string
		path       string
		byteRange  string
		wantStatus int
		wantBody   string
	}{
		{"full image", http.MethodGet, "", "", http.StatusOK, "patched-iso-image"},
		{"head", http.MethodHead, "", "", http.StatusOK, ""},
		{"range", http.MethodGet, "", "bytes=8-10", http.StatusPartialContent, "iso"},
		{"no callbacks", http.MethodGet, "/phonehome", "", http.StatusNotFound, "404 page not found\n"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			target := isoURL
			if tc.path != "" {
				target = strings.TrimSuffix(isoURL, "/provision.iso") + tc.path
			}
			req, err := http.NewRequest(tc.method, target, nil)
			if err != nil {
				t.Fatal(err)
			}
			if tc.byteRange != "" {
				req.Header.Set("Range", tc.byteRange)
			}
			resp, err := client.Do(req)
			if err != nil {
				t.Fatal(err)
			}
			defer resp.Body.Close()
			body, err := io.ReadAll(resp.Body)
			if err != nil {
				t.Fatal(err)
			}
			if resp.StatusCode != tc.wantStatus || string(body) != tc.wantBody {
				t.Fatalf("response = %d %q, want %d %q", resp.StatusCode, body, tc.wantStatus, tc.wantBody)
			}
			if tc.method == http.MethodHead && resp.ContentLength != int64(len("patched-iso-image")) {
				t.Errorf("HEAD Content-Length = %d", resp.ContentLength)
			}
			if tc.byteRange != "" && resp.Header.Get("Content-Range") != "bytes 8-10/17" {
				t.Errorf("Content-Range = %q", resp.Header.Get("Content-Range"))
			}
		})
	}
	if err := closeHTTPS(); err != nil {
		t.Fatal(err)
	}
	if resp, err := client.Get(isoURL); err == nil {
		resp.Body.Close()
		t.Fatal("HTTPS listener still accepts requests after cleanup")
	}
}

func TestISOHTTPSSelfSignedCertificate(t *testing.T) {
	for _, host := range []string{"127.0.0.1", "iso.example.test"} {
		t.Run(host, func(t *testing.T) {
			config := ISOHTTPSConfig{SelfSigned: true}
			cert, err := isoHTTPSCertificate(config, host)
			if err != nil {
				t.Fatal(err)
			}
			leaf, err := x509.ParseCertificate(cert.Certificate[0])
			if err != nil {
				t.Fatal(err)
			}
			roots := x509.NewCertPool()
			roots.AddCert(leaf)
			if _, err := leaf.Verify(x509.VerifyOptions{Roots: roots, DNSName: host}); err != nil {
				t.Fatalf("verify generated server certificate: %v", err)
			}
			if remaining := time.Until(leaf.NotAfter); remaining <= 0 || remaining > 24*time.Hour {
				t.Fatalf("unexpected certificate lifetime: %s", remaining)
			}
			next, err := isoHTTPSCertificate(config, host)
			if err != nil {
				t.Fatal(err)
			}
			if bytes.Equal(cert.Certificate[0], next.Certificate[0]) {
				t.Fatal("certificate was reused across invocations")
			}
		})
	}
}

func TestISOHTTPSStartupErrors(t *testing.T) {
	for _, tc := range []struct {
		name   string
		config ISOHTTPSConfig
	}{
		{"no certificate source", ISOHTTPSConfig{}},
		{"missing key", ISOHTTPSConfig{CertFile: "absent.crt"}},
		{"missing files", ISOHTTPSConfig{CertFile: "absent.crt", KeyFile: "absent.key"}},
		{"conflicting sources", ISOHTTPSConfig{SelfSigned: true, CertFile: "absent.crt"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if _, closeHTTPS, err := startISOHTTPS(tc.config, "127.0.0.1", nil, func(string) {}); err == nil {
				closeHTTPS()
				t.Fatal("expected invalid TLS configuration to fail")
			}
		})
	}
	listener, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	config := ISOHTTPSConfig{SelfSigned: true, ListenPort: uint16(listener.Addr().(*net.TCPAddr).Port)}
	if _, closeHTTPS, err := startISOHTTPS(config, "127.0.0.1", nil, func(string) {}); err == nil {
		closeHTTPS()
		t.Fatal("expected occupied HTTPS port to fail")
	}
}

func TestISOHTTPSConfigDecoding(t *testing.T) {
	parser := viper.New()
	parser.SetConfigType("yaml")
	if err := parser.ReadConfig(strings.NewReader("isoHttps:\n  listenPort: 4001\n  selfSigned: true\n")); err != nil {
		t.Fatal(err)
	}
	var config NetLaunchConfig
	if err := parser.UnmarshalExact(&config); err != nil {
		t.Fatal(err)
	}
	if config.ISOHTTPS == nil || !config.ISOHTTPS.SelfSigned || config.ISOHTTPS.ListenPort != 4001 {
		t.Fatalf("ISO HTTPS configuration was not decoded: %+v", config.ISOHTTPS)
	}
}

func TestRunNetlaunchISOScheme(t *testing.T) {
	for _, useHTTPS := range []bool{false, true} {
		t.Run(fmt.Sprintf("https=%v", useHTTPS), func(t *testing.T) {
			iso := []byte("runtime-iso-content")
			isoPath := filepath.Join(t.TempDir(), "installer.iso")
			if err := os.WriteFile(isoPath, iso, 0600); err != nil {
				t.Fatal(err)
			}
			fixtures := map[string]string{
				"GET /redfish/v1/":                          `{"Systems":{"@odata.id":"/redfish/v1/Systems"},"Managers":{"@odata.id":"/redfish/v1/Managers"},"Links":{"Sessions":{"@odata.id":"/redfish/v1/SessionService/Sessions"}}}`,
				"GET /redfish/v1/Systems":                   `{"Members":[{"@odata.id":"/redfish/v1/Systems/1"}]}`,
				"GET /redfish/v1/Systems/1":                 `{"@odata.id":"/redfish/v1/Systems/1","PowerState":"Off"}`,
				"GET /redfish/v1/Managers":                  `{"Members":[{"@odata.id":"/redfish/v1/Managers/1"}]}`,
				"GET /redfish/v1/Managers/1":                `{"@odata.id":"/redfish/v1/Managers/1","VirtualMedia":{"@odata.id":"/redfish/v1/Managers/1/VirtualMedia"}}`,
				"GET /redfish/v1/Managers/1/VirtualMedia":   `{"Members":[{"@odata.id":"/redfish/v1/Managers/1/VirtualMedia/1"}]}`,
				"GET /redfish/v1/Managers/1/VirtualMedia/1": `{"@odata.id":"/redfish/v1/Managers/1/VirtualMedia/1","MediaTypes":["CD"],"Actions":{"#VirtualMedia.InsertMedia":{"target":"/redfish/v1/Managers/1/VirtualMedia/1/Actions/VirtualMedia.InsertMedia"}}}`,
			}
			// This mock BMC explicitly accepts the per-invocation self-signed certificate.
			transport := &http.Transport{TLSClientConfig: &tls.Config{InsecureSkipVerify: true}}
			defer transport.CloseIdleConnections()
			imageClient := &http.Client{Transport: transport, Timeout: 5 * time.Second}
			images := make(chan string, 1)
			server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				key := req.Method + " " + req.URL.Path
				if fixture, ok := fixtures[key]; ok {
					fmt.Fprint(w, fixture)
					return
				}
				if key == "POST /redfish/v1/SessionService/Sessions" {
					w.Header().Set("X-Auth-Token", "test-token")
					w.Header().Set("Location", "/redfish/v1/SessionService/Sessions/1")
					w.WriteHeader(http.StatusCreated)
					return
				}
				if key != "POST /redfish/v1/Managers/1/VirtualMedia/1/Actions/VirtualMedia.InsertMedia" {
					t.Errorf("unexpected BMC request: %s", key)
					http.NotFound(w, req)
					return
				}
				var payload struct{ Image string }
				if err := json.NewDecoder(req.Body).Decode(&payload); err != nil {
					t.Errorf("decode InsertMedia: %v", err)
				} else {
					images <- payload.Image
					resp, err := imageClient.Get(payload.Image)
					if err != nil {
						t.Errorf("fetch ISO: %v", err)
					} else {
						defer resp.Body.Close()
						body, err := io.ReadAll(resp.Body)
						if err != nil || resp.StatusCode != http.StatusOK || !bytes.Equal(body, iso) {
							t.Errorf("ISO fetch: status=%d, body=%q, error=%v", resp.StatusCode, body, err)
						}
						if useHTTPS {
							if resp.TLS == nil {
								t.Error("ISO was not fetched over TLS")
							} else if err := resp.TLS.PeerCertificates[0].VerifyHostname("127.0.0.1"); err != nil {
								t.Errorf("ISO certificate address: %v", err)
							}
						}
					}
				}
				// Stop before boot-device or power-on operations.
				w.WriteHeader(http.StatusBadRequest)
				fmt.Fprint(w, `{"error":{"code":"Test.Stop","message":"stop after ISO fetch"}}`)
			}))
			defer server.Close()
			endpoint, err := url.Parse(server.URL)
			if err != nil {
				t.Fatal(err)
			}
			host, port, err := net.SplitHostPort(endpoint.Host)
			if err != nil {
				t.Fatal(err)
			}
			config := &NetLaunchConfig{
				IsoPath: isoPath,
				Netlaunch: HostConnectionConfiguration{
					AnnounceIp: &host,
					Bmc:        &bmc.Bmc{Ip: host, Port: &port, Username: "test-user", Password: "test-password"},
				},
			}
			if useHTTPS {
				config.ISOHTTPS = &ISOHTTPSConfig{SelfSigned: true}
			}
			ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
			defer cancel()
			if err := RunNetlaunch(ctx, config); err == nil || !strings.Contains(err.Error(), "stop after ISO fetch") {
				t.Fatalf("unexpected deployment outcome: %v", err)
			}
			select {
			case image := <-images:
				wantScheme := "http://"
				if useHTTPS {
					wantScheme = "https://"
				}
				if !strings.HasPrefix(image, wantScheme) {
					t.Fatalf("BMC image URL = %q, want %s", image, wantScheme)
				}
			default:
				t.Fatal("BMC did not receive an ISO URL")
			}
		})
	}
}
