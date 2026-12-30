package azure

import (
	"errors"
	"slices"
	"strings"
	"testing"
	"time"
)

func TestVmSizes(t *testing.T) {
	cases := map[string][]string{
		"Standard_D2ds_v5":                      {"Standard_D2ds_v5"},
		" Standard_D2ds_v5 , Standard_D2ds_v4 ": {"Standard_D2ds_v5", "Standard_D2ds_v4"},
		"Standard_D2ds_v5,,Standard_D2s_v5,":    {"Standard_D2ds_v5", "Standard_D2s_v5"},
		"":                                      nil,
	}
	for input, want := range cases {
		if got := (AzureConfig{Size: input}).VmSizes(); !slices.Equal(got, want) {
			t.Errorf("VmSizes(%q) = %v, want %v", input, got, want)
		}
	}
}

func TestIsVmSizeUnavailable(t *testing.T) {
	cases := map[string]bool{
		"(SkuNotAvailable) The requested VM size for resource 'Following SKUs have failed for Capacity Restrictions: Standard_D2ds_v5' is currently not available in location 'eastus2'.": true,
		"ProvisioningState/failed/AllocationFailed":                                                                                                                true,
		"(ZonalAllocationFailed) Allocation failed.":                                                                                                               true,
		"(OverconstrainedAllocationRequest) Allocation failed.":                                                                                                    true,
		"(OverconstrainedZonalAllocationRequest) Allocation failed.":                                                                                               true,
		"(QuotaExceeded) Operation could not be completed as it results in exceeding approved standardDDSv4Family Cores quota.":                                    true,
		"(OperationNotAllowed) Operation could not be completed as it results in exceeding approved standardDSv5Family Cores quota.":                               true,
		"(QuotaExceeded) Operation could not be completed as it results in exceeding approved Total Regional Cores quota.":                                         false,
		"(OperationNotAllowed) Operation could not be completed as it results in exceeding approved Total Regional Cores quota.":                                   false,
		"(QuotaExceeded) Operation could not be completed as it results in exceeding approved Total Regional Cores quota. Additional details: standardDDSv4Family": false,
		"(AuthorizationFailed) The client does not have authorization to perform action.":                                                                          false,
		"(InvalidParameter) The value of parameter imageReference is invalid.":                                                                                     false,
	}
	for output, want := range cases {
		if got := isVmSizeUnavailable(output); got != want {
			t.Errorf("isVmSizeUnavailable(%q) = %v, want %v", output, got, want)
		}
	}
}

func TestClassifyVmReadError(t *testing.T) {
	cases := []struct {
		stderr string
		want   vmReadErrorKind
	}{
		// VM not created yet. The (NotFound) text is verbatim from a failed scale run.
		{"ERROR: (NotFound) The entity was not found in this Azure location.", vmReadNotCreated},
		{"ERROR: (ResourceNotFound) The Resource 'Microsoft.Compute/virtualMachines/vm' under resource group 'rg' was not found.", vmReadNotCreated},
		// Transient.
		{"ERROR: (OperationNotAllowed) The server rejected the request because too many requests have been received for this subscription.\nCode: OperationNotAllowed\nException Details:\t(TooManyRequests) {\"operationGroup\":\"GetVM30Min\"}", vmReadTransient},
		{"ERROR: (RetryableErrorDueToAnotherOperation) Operation is not allowed because another operation is in progress.", vmReadTransient},
		{"ERROR: (InternalServerError) An unexpected error occured while processing the request.", vmReadTransient},
		{"ERROR: (ServiceUnavailable) The service is temporarily unavailable.", vmReadTransient},
		{"ERROR: (GatewayTimeout) The gateway did not receive a response within the specified time period.", vmReadTransient},
		{"ERROR: (BadGateway) The server received an invalid response.", vmReadTransient},
		{"ERROR: Operation returned an invalid status 'Service Unavailable'", vmReadTransient},
		{"ERROR: Operation returned an invalid status 'Bad Gateway'", vmReadTransient},
		{"ERROR: ('Connection aborted.', ConnectionResetError(104, 'Connection reset by peer'))", vmReadTransient},
		{"ERROR: HTTPSConnectionPool(host='management.azure.com', port=443): Read timed out. (read timeout=300)", vmReadTransient},
		{"ERROR: HTTPSConnectionPool(host='management.azure.com', port=443): Max retries exceeded with url: /subscriptions/s", vmReadTransient},
		{"ERROR: HTTPSConnection(host='management.azure.com', port=443): Failed to establish a new connection: [Errno 1] Operation not permitted", vmReadTransient},
		{"ERROR: AADSTS90033: A transient error has occurred. Please try again.", vmReadTransient},
		// Fatal.
		{"ERROR: (AuthorizationFailed) The client does not have authorization.\nAADSTS90033: A transient error has occurred. Please try again.", vmReadFatal},
		{"ERROR: AADSTS90033: A transient error has occurred. Please try again.\nAADSTS700024: Client assertion is not within its valid time range.", vmReadFatal},
		{"ERROR: (AuthorizationFailed) The client does not have authorization to perform action 'Microsoft.Compute/virtualMachines/read'.", vmReadFatal},
		{"ERROR: (InvalidAuthenticationTokenTenant) The access token is from the wrong issuer.", vmReadFatal},
		{"ERROR: (ExpiredAuthenticationToken) The access token expiry UTC time is earlier than current UTC time.", vmReadFatal},
		{"ERROR: Please run 'az login' to setup account.", vmReadFatal},
		{"ERROR: AADSTS700024: Client assertion is not within its valid time range.", vmReadFatal},
		{"ERROR: (ParentResourceNotFound) Failed to perform 'read' on resource(s) of type 'virtualMachines', because the parent resource '/subscriptions/s/resourceGroups/rg' could not be found.", vmReadFatal},
		{"ERROR: (ResourceGroupNotFound) Resource group 'rg' could not be found.", vmReadFatal},
		{"ERROR: (InvalidParameter) The value of parameter vmName is invalid.", vmReadFatal},
		{"", vmReadFatal},
	}
	for _, tc := range cases {
		if got := classifyVmReadError(tc.stderr); got != tc.want {
			t.Errorf("classifyVmReadError(%q) = %v, want %v", tc.stderr, got, tc.want)
		}
	}
}

func TestNextAllocationPoll(t *testing.T) {
	cases := []struct {
		transient, bootDiagnosticsEnabled bool
		want                              time.Duration
	}{
		{transient: false, bootDiagnosticsEnabled: false, want: bootDiagnosticsPollInterval},
		{transient: false, bootDiagnosticsEnabled: true, want: allocationPollInterval},
		{transient: true, bootDiagnosticsEnabled: false, want: allocationPollInterval},
		{transient: true, bootDiagnosticsEnabled: true, want: allocationPollInterval},
	}
	for _, tc := range cases {
		if got := nextAllocationPoll(tc.transient, tc.bootDiagnosticsEnabled); got != tc.want {
			t.Errorf("nextAllocationPoll(%v, %v) = %v, want %v", tc.transient, tc.bootDiagnosticsEnabled, got, tc.want)
		}
	}
}

func TestClassifyAllocation(t *testing.T) {
	cases := []struct {
		name             string
		instanceView     string
		deploymentErrors string
		want             allocationState
		wantEligible     bool
	}{
		{name: "vm not created yet", instanceView: "", deploymentErrors: "[]", want: allocationPending},
		{name: "creating", instanceView: `{"state":"Creating","codes":null}`, deploymentErrors: "[]", want: allocationPending},
		{name: "starting", instanceView: `{"state":"Creating","codes":["ProvisioningState/creating","PowerState/starting"]}`, deploymentErrors: "[]", want: allocationSucceeded},
		{name: "running", instanceView: `{"state":"Updating","codes":["PowerState/running"]}`, deploymentErrors: "[]", want: allocationSucceeded},
		{name: "succeeded", instanceView: `{"state":"Succeeded","codes":[]}`, deploymentErrors: "[]", want: allocationSucceeded},
		{
			name:         "allocation failed",
			instanceView: `{"state":"Failed","codes":["ProvisioningState/failed/AllocationFailed"]}`,
			want:         allocationFailed, wantEligible: true,
		},
		{
			name:         "failed status before state updates",
			instanceView: `{"state":"Creating","codes":["ProvisioningState/failed/ZonalAllocationFailed"]}`,
			want:         allocationFailed, wantEligible: true,
		},
		{
			name:             "failed for another reason",
			instanceView:     `{"state":"Failed","codes":["ProvisioningState/failed/OSProvisioningTimedOut"]}`,
			deploymentErrors: `[{"code":"OSProvisioningTimedOut"}]`,
			want:             allocationFailed,
		},
		{
			name:             "deployment failed before the vm existed",
			instanceView:     "",
			deploymentErrors: `[{"code":"DeploymentFailed","details":[{"code":"OverconstrainedAllocationRequest"}]}]`,
			want:             allocationFailed, wantEligible: true,
		},
		{
			name:             "deployment failed for another reason",
			instanceView:     "",
			deploymentErrors: `[{"code":"InvalidParameter"}]`,
			want:             allocationFailed,
		},
		{name: "unreadable instance view", instanceView: "not json", deploymentErrors: "[]", want: allocationPending},
	}
	for _, tc := range cases {
		state, detail := classifyAllocation(tc.instanceView, tc.deploymentErrors)
		if state != tc.want {
			t.Errorf("%s: state = %v, want %v", tc.name, state, tc.want)
			continue
		}
		if state == allocationFailed && isVmSizeUnavailable(detail) != tc.wantEligible {
			t.Errorf("%s: eligible = %v, want %v (detail %q)", tc.name, !tc.wantEligible, tc.wantEligible, detail)
		}
	}
}

func TestCreateWithFallback(t *testing.T) {
	syncUnavailable := func(size string) error { return &vmSizeUnavailableError{size: size} }
	asyncUnavailable := func(size string) error {
		return &vmSizeUnavailableError{size: size, resourcesCreated: true}
	}
	otherErr := errors.New("authorization failed")

	cases := []struct {
		name       string
		results    map[string]error
		resetErr   error
		wantSize   string
		wantErr    string
		wantTried  []string
		wantResets int
	}{
		{
			name:      "first size works",
			results:   map[string]error{},
			wantSize:  "a",
			wantTried: []string{"a"},
		},
		{
			name:      "synchronous rejection moves on without reset",
			results:   map[string]error{"a": syncUnavailable("a")},
			wantSize:  "b",
			wantTried: []string{"a", "b"},
		},
		{
			name:       "async failure resets before next size",
			results:    map[string]error{"a": asyncUnavailable("a"), "b": asyncUnavailable("b")},
			wantSize:   "c",
			wantTried:  []string{"a", "b", "c"},
			wantResets: 2,
		},
		{
			name:      "other error stops",
			results:   map[string]error{"a": otherErr},
			wantErr:   "authorization failed",
			wantTried: []string{"a"},
		},
		{
			name:       "every size unavailable",
			results:    map[string]error{"a": syncUnavailable("a"), "b": asyncUnavailable("b"), "c": asyncUnavailable("c")},
			wantErr:    "size c",
			wantTried:  []string{"a", "b", "c"},
			wantResets: 1,
		},
		{
			name:       "reset failure stops",
			results:    map[string]error{"a": asyncUnavailable("a")},
			resetErr:   errors.New("group delete failed"),
			wantErr:    "group delete failed",
			wantTried:  []string{"a"},
			wantResets: 1,
		},
	}
	for _, tc := range cases {
		var tried []string
		resets := 0
		size, err := createWithFallback(
			[]string{"a", "b", "c"},
			func(size string) error {
				tried = append(tried, size)
				return tc.results[size]
			},
			func() error {
				resets++
				return tc.resetErr
			},
		)
		if tc.wantErr == "" {
			if err != nil {
				t.Errorf("%s: unexpected error: %v", tc.name, err)
			}
		} else if err == nil || !strings.Contains(err.Error(), tc.wantErr) {
			t.Errorf("%s: error = %v, want containing %q", tc.name, err, tc.wantErr)
		}
		if size != tc.wantSize {
			t.Errorf("%s: size = %q, want %q", tc.name, size, tc.wantSize)
		}
		if !slices.Equal(tried, tc.wantTried) {
			t.Errorf("%s: tried %v, want %v", tc.name, tried, tc.wantTried)
		}
		if resets != tc.wantResets {
			t.Errorf("%s: resets = %d, want %d", tc.name, resets, tc.wantResets)
		}
	}
}
