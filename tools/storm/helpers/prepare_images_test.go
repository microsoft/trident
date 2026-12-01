package helpers

import (
	"strings"
	"testing"

	"github.com/microsoft/storm"
)

type imageCopySkipCase struct{ storm.TestCase }

func (*imageCopySkipCase) Skip(reason string) { panic(reason) }

func TestRegularImageSkipDoesNotRequirePayload(t *testing.T) {
	helper := PrepareImages{}
	helper.args.RegularImageName = "skip"
	helper.args.RegularTestImageDir = t.TempDir()
	defer func() {
		reason, ok := recover().(string)
		if !ok || !strings.Contains(reason, "regular image copy as per configuration") {
			t.Fatalf("expected explicit regular-image skip, got %q", reason)
		}
	}()
	if err := helper.copyRegularImages(&imageCopySkipCase{}); err != nil {
		t.Fatalf("skip tried to prepare a payload: %v", err)
	}
	t.Fatal("explicit skip did not stop the image-copy case")
}
