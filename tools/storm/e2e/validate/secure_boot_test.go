package validate

import "testing"

func TestEfivarBooleanReadsValueAfterAttributes(t *testing.T) {
	for _, value := range []byte{0, 1} {
		got, err := efivarBoolean(string([]byte{7, 0, 0, 0, value}), value)
		if err != nil {
			t.Fatal(err)
		}
		if got != value {
			t.Fatalf("got %d, expected %d", got, value)
		}
	}
}

func TestEfivarBooleanRejectsMalformedOrNonBooleanData(t *testing.T) {
	for _, data := range []string{"", "\x01", "\x07\x00\x00\x00", "\x07\x00\x00\x00\x02", "\x07\x00\x00\x00\x01\x00"} {
		if _, err := efivarBoolean(data, 1); err == nil {
			t.Fatalf("invalid EFI value %q was accepted", data)
		}
	}
}

func TestEfivarBooleanRejectsDisabledEnforcementAndSetupMode(t *testing.T) {
	for _, state := range []struct{ observed, expected byte }{{0, 1}, {1, 0}} {
		observed, err := efivarBoolean(string([]byte{7, 0, 0, 0, state.observed}), state.expected)
		if err == nil {
			t.Fatal("unexpected firmware mode was accepted")
		}
		if observed != state.observed {
			t.Fatalf("observed firmware state was lost: got %d", observed)
		}
	}
}
