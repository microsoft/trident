package installer

import "testing"

func TestConsoleText(t *testing.T) {
	raw := []byte{2, 4, 0, 0}
	for _, character := range []byte("abcdefgh") {
		raw = append(raw, character, 7)
	}

	text, err := consoleText(raw)
	if err != nil || text != "abcd\nefgh\n" {
		t.Fatalf("text=%q err=%v", text, err)
	}
	for _, bad := range [][]byte{nil, {2, 4}, {0, 0, 0, 0}, raw[:len(raw)-1]} {
		if _, err := consoleText(bad); err == nil {
			t.Fatalf("accepted malformed console %v", bad)
		}
	}
}

func TestTerminalModesIncludeReadline(t *testing.T) {
	for _, test := range []struct {
		mode      string
		ui, valid bool
	}{
		{"-isig -icanon -echo", true, true},
		{"isig -icanon -echo", false, true},
		{"isig icanon echo", false, true},
		{"isig -icanon -echo", true, false},
		{"-isig -icanon -echo", false, false},
	} {
		if got := terminalModeMatches(test.mode, test.ui); got != test.valid {
			t.Fatalf("mode=%q ui=%v: got %v", test.mode, test.ui, got)
		}
	}

}

func TestSerialSeparatesInstallerFromSystemOutput(t *testing.T) {
	record := "00:00 [TRIDENT:INFO] " + logMarker + "\n"
	for _, test := range []struct {
		output string
		valid  bool
	}{
		{record + "\x1b[32mStarted system service\x1b[0m\n00:01 [INST:INFO] complete\n", true},
		{"missing daemon output", false},
		{record + "\x1b[?1049h", false},
		{record + "00:01 [INST:INFO] \x1b[32mcolour", false},
		{record + secretMarker, false},
		{record + "host login:", false},
	} {
		if err := validateSerial([]byte(test.output)); (err == nil) != test.valid {
			t.Fatalf("output=%q valid=%v err=%v", test.output, test.valid, err)
		}
	}
}
