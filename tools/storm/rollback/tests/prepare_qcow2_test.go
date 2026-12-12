package tests

import (
	"slices"
	"testing"

	stormrollbackconfig "tridenttools/storm/rollback/utils/config"
)

func TestImageCustomizerPreviewFeatures(t *testing.T) {
	for _, tc := range []struct {
		distro string
		uki    bool
		want   []string
	}{
		{"azl3", false, []string{"reinitialize-verity"}},
		{"azl4", false, []string{"reinitialize-verity", "preview-distro-version"}},
		{"azl3", true, []string{"reinitialize-verity", "uki"}},
		{"azl4", true, []string{"reinitialize-verity", "preview-distro-version", "uki"}},
	} {
		got := imageCustomizerPreviewFeatures(stormrollbackconfig.TestConfig{Distro: tc.distro, Uki: tc.uki})
		if !slices.Equal(got, tc.want) {
			t.Fatalf("distro=%s uki=%v: got %v, want %v", tc.distro, tc.uki, got, tc.want)
		}
	}
}
