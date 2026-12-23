package azure

import (
	"slices"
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
		"(ZonalAllocationFailed) Allocation failed.":            true,
		"(OverconstrainedAllocationRequest) Allocation failed.": true,
		"(OperationNotAllowed) Operation could not be completed as it results in exceeding approved standardDDSv4Family Cores quota.": true,
		"(AuthorizationFailed) The client does not have authorization to perform action.":                                             false,
		"(InvalidParameter) The value of parameter imageReference is invalid.":                                                        false,
	}
	for output, want := range cases {
		if got := isVmSizeUnavailable(output); got != want {
			t.Errorf("isVmSizeUnavailable(%q) = %v, want %v", output, got, want)
		}
	}
}
