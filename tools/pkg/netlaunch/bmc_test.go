package netlaunch

import (
	"context"
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"sync/atomic"
	"testing"
	"time"
)

func TestRedfishActionTransportHeaders(t *testing.T) {
	for _, tc := range []struct {
		name   string
		method string
		path   string
		strip  bool
	}{
		{"reset", http.MethodPost, "/redfish/v1/Systems/1/Actions/ComputerSystem.Reset", true},
		{"insert media", http.MethodPost, "/redfish/v1/Managers/1/VirtualMedia/1/Actions/VirtualMedia.InsertMedia", true},
		{"eject media", http.MethodPost, "/redfish/v1/Managers/1/VirtualMedia/1/Actions/VirtualMedia.EjectMedia", true},
		{"boot patch", http.MethodPatch, "/redfish/v1/Systems/1", false},
		{"action patch", http.MethodPatch, "/redfish/v1/Systems/1/Actions/ComputerSystem.Reset", false},
		{"action get", http.MethodGet, "/redfish/v1/Systems/1/Actions/ComputerSystem.Reset", false},
		{"session post", http.MethodPost, "/redfish/v1/SessionService/Sessions", false},
		{"non-Redfish action", http.MethodPost, "/api/Actions/Reset", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
				want := `"parent-etag"`
				if tc.strip {
					want = ""
				}
				if got := req.Header.Get("If-Match"); got != want {
					t.Errorf("If-Match = %q, want %q", got, want)
				}
				if got := req.Header.Get("X-Auth-Token"); got != "session-token" {
					t.Errorf("X-Auth-Token = %q, want session-token", got)
				}
				w.WriteHeader(http.StatusNoContent)
			}))
			defer server.Close()

			req, err := http.NewRequest(tc.method, server.URL+tc.path, nil)
			if err != nil {
				t.Fatal(err)
			}
			req.Header.Set("If-Match", `"parent-etag"`)
			req.Header.Set("X-Auth-Token", "session-token")
			transport := redfishActionTransport{RoundTripper: server.Client().Transport}
			resp, err := transport.RoundTrip(req)
			if err != nil {
				t.Fatal(err)
			}
			resp.Body.Close()
			if got := req.Header.Get("If-Match"); got != `"parent-etag"` {
				t.Errorf("original request If-Match changed to %q", got)
			}
		})
	}
}

func TestBMCClientPowerOffWithResourceETag(t *testing.T) {
	var resets atomic.Int32
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch req.Method + " " + req.URL.Path {
		case "GET /redfish/v1/":
			fmt.Fprint(w, `{"@odata.id":"/redfish/v1/","RedfishVersion":"1.16.0","Systems":{"@odata.id":"/redfish/v1/Systems"},"Links":{"Sessions":{"@odata.id":"/redfish/v1/SessionService/Sessions"}}}`)
		case "POST /redfish/v1/SessionService/Sessions":
			w.Header().Set("X-Auth-Token", "session-token")
			w.Header().Set("Location", "/redfish/v1/SessionService/Sessions/1")
			w.WriteHeader(http.StatusCreated)
			fmt.Fprint(w, `{}`)
		case "GET /redfish/v1/Systems":
			fmt.Fprint(w, `{"Members":[{"@odata.id":"/redfish/v1/Systems/1"}]}`)
		case "GET /redfish/v1/Systems/1":
			w.Header().Set("ETag", `"parent-etag"`)
			fmt.Fprint(w, `{"@odata.id":"/redfish/v1/Systems/1","PowerState":"On","Actions":{"#ComputerSystem.Reset":{"target":"/redfish/v1/Systems/1/Actions/ComputerSystem.Reset","ResetType@Redfish.AllowableValues":["ForceOff"]}}}`)
		case "POST /redfish/v1/Systems/1/Actions/ComputerSystem.Reset":
			if req.Header.Get("If-Match") != "" {
				http.Error(w, "parent ETag is not valid for the action", http.StatusPreconditionFailed)
				return
			}
			var payload struct {
				ResetType string
			}
			if err := json.NewDecoder(req.Body).Decode(&payload); err != nil {
				t.Errorf("decode reset payload: %v", err)
				w.WriteHeader(http.StatusBadRequest)
				return
			}
			if payload.ResetType != "ForceOff" || req.Header.Get("X-Auth-Token") != "session-token" {
				t.Errorf("unexpected reset request: payload=%+v, token=%q", payload, req.Header.Get("X-Auth-Token"))
				w.WriteHeader(http.StatusBadRequest)
				return
			}
			resets.Add(1)
			w.WriteHeader(http.StatusNoContent)
		case "DELETE /redfish/v1/SessionService/Sessions/1":
			w.WriteHeader(http.StatusNoContent)
		default:
			t.Errorf("unexpected request: %s %s", req.Method, req.URL.Path)
			http.NotFound(w, req)
		}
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
	client := newBMCClient(host, "test-user", "test-password", port)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := client.Open(ctx); err != nil {
		t.Fatalf("open BMC: %v", err)
	}
	defer client.Close(ctx)
	if ok, err := client.SetPowerState(ctx, "off"); err != nil || !ok {
		t.Fatalf("power off: ok=%v, error=%v", ok, err)
	}
	if got := resets.Load(); got != 1 {
		t.Fatalf("reset requests = %d, want 1", got)
	}
}
