package virtdeploy

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestStoragePoolPaths(t *testing.T) {
	config := VirtDeployConfig{Namespace: "owned"}
	pool, nvram, err := config.storagePoolPaths(true)
	if err != nil {
		t.Fatal(err)
	}
	if pool != "/var/lib/libvirt/owned" || nvram != "/var/lib/owned-nvram" {
		t.Fatalf("default paths changed: %q, %q", pool, nvram)
	}
	config.StorageDirectory = storageTestRoot(t)
	pool, nvram, err = config.storagePoolPaths(true)
	if err != nil {
		t.Fatal(err)
	}
	if pool != filepath.Join(config.StorageDirectory, "owned") || nvram != filepath.Join(config.StorageDirectory, "owned-nvram") {
		t.Fatalf("custom paths escaped storage directory: %q, %q", pool, nvram)
	}
}

func TestStoragePoolPathsRejectUnsafeSelection(t *testing.T) {
	root := storageTestRoot(t)
	for _, namespace := range []string{"", ".", "..", "../foreign", `..\foreign`} {
		config := VirtDeployConfig{Namespace: namespace, StorageDirectory: root}
		if _, _, err := config.storagePoolPaths(true); err == nil {
			t.Errorf("accepted unsafe namespace %q", namespace)
		}
	}
	file := filepath.Join(root, "file")
	if err := os.WriteFile(file, nil, 0600); err != nil {
		t.Fatal(err)
	}
	for _, path := range []string{"/", "relative", file, root + string(filepath.Separator) + "..", filepath.Join(root, "missing")} {
		config := VirtDeployConfig{Namespace: "owned", StorageDirectory: path}
		if _, _, err := config.storagePoolPaths(true); err == nil {
			t.Errorf("accepted unsafe storage directory %q", path)
		}
	}

	link := filepath.Join(root, "link")
	if err := os.Symlink(root, link); err != nil {
		t.Fatal(err)
	}
	for _, path := range []string{link, filepath.Join(link, "link")} {
		config := VirtDeployConfig{Namespace: "owned", StorageDirectory: path}
		if _, _, err := config.storagePoolPaths(true); err == nil {
			t.Errorf("accepted symlink storage directory %q", path)
		}
	}
}

func TestStoragePoolPathsRejectExistingTargetsBeforeCreation(t *testing.T) {
	for _, suffix := range []string{"", "-nvram"} {
		t.Run(suffix, func(t *testing.T) {
			root := storageTestRoot(t)
			target := filepath.Join(root, "owned"+suffix)
			if err := os.Mkdir(target, 0755); err != nil {
				t.Fatal(err)
			}
			config := VirtDeployConfig{Namespace: "owned", StorageDirectory: root}
			if _, err := CreateResources(config); err == nil || !strings.Contains(err.Error(), "custom namespace storage path already exists") {
				t.Fatalf("existing target was not rejected before creation: %v", err)
			}
			if _, err := os.Stat(target); err != nil {
				t.Fatalf("existing target was modified: %v", err)
			}
		})
	}
}
