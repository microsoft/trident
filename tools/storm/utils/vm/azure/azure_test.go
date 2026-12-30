package azure

import (
	"errors"
	"slices"
	"strings"
	"testing"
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

func TestIsResourceNotFound(t *testing.T) {
	cases := map[string]bool{
		"ERROR: (ResourceNotFound) The Resource 'Microsoft.Compute/virtualMachines/vm' under resource group 'rg' was not found.":                                                                  true,
		"ERROR: (NotFound) The entity was not found in this Azure location.":                                                                                                                      true,
		"ERROR: (AuthorizationFailed) The client does not have authorization to perform action 'Microsoft.Compute/virtualMachines/read'.":                                                         false,
		"ERROR: (TooManyRequests) The request is being throttled.":                                                                                                                                false,
		"ERROR: (ResourceGroupNotFound) Resource group 'rg' could not be found.":                                                                                                                  false,
		"ERROR: (ParentResourceNotFound) Failed to perform 'read' on resource(s) of type 'virtualMachines', because the parent resource '/subscriptions/s/resourceGroups/rg' could not be found.": false,
		"ERROR: Please run 'az login' to setup account.":                                                                                                                                          false,
		"": false,
	}
	for stderr, want := range cases {
		if got := isResourceNotFound(stderr); got != want {
			t.Errorf("isResourceNotFound(%q) = %v, want %v", stderr, got, want)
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
