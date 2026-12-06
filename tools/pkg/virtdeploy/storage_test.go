package virtdeploy

import (
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"testing"

	"github.com/digitalocean/go-libvirt"
)

var storagePermissionError = errors.New("storage permission denied")

func storageTestRoot(t *testing.T) string {
	t.Helper()
	root, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	return root
}

type storageTestClient struct {
	domains  []libvirt.Domain
	networks []libvirt.Network
	pools    []libvirt.StoragePool
	xml      string
	failure  string
	deleted  bool
	target   string
}

func (c *storageTestClient) operationError(operation string) error {
	if c.failure == operation {
		return storagePermissionError
	}
	return nil
}

func (c *storageTestClient) ConnectListAllDomains(int32, libvirt.ConnectListAllDomainsFlags) ([]libvirt.Domain, uint32, error) {
	return c.domains, uint32(len(c.domains)), c.operationError("domains")
}

func (c *storageTestClient) ConnectListAllNetworks(int32, libvirt.ConnectListAllNetworksFlags) ([]libvirt.Network, uint32, error) {
	return c.networks, uint32(len(c.networks)), c.operationError("networks")
}

func (c *storageTestClient) ConnectListAllStoragePools(int32, libvirt.ConnectListAllStoragePoolsFlags) ([]libvirt.StoragePool, uint32, error) {
	return c.pools, uint32(len(c.pools)), c.operationError("pools")
}

func (c *storageTestClient) StoragePoolGetXMLDesc(libvirt.StoragePool, libvirt.StorageXMLFlags) (string, error) {
	return c.xml, c.operationError("xml")
}

func (c *storageTestClient) StoragePoolDelete(libvirt.StoragePool, libvirt.StoragePoolDeleteFlags) error {
	if err := c.operationError("delete"); err != nil {
		return err
	}
	c.deleted = true
	return os.Remove(c.target)
}

func TestCustomStoragePreflightRejectsExistingResourcesAndReadErrors(t *testing.T) {
	for _, kind := range []string{"domains", "networks", "pools"} {
		t.Run(kind, func(t *testing.T) {
			client := &storageTestClient{}
			switch kind {
			case "domains":
				client.domains = []libvirt.Domain{{Name: "owned-vm-0"}}
			case "networks":
				client.networks = []libvirt.Network{{Name: "owned-network"}}
			case "pools":
				client.pools = []libvirt.StoragePool{{Name: "owned-pool"}}
			}
			beforeDomains := append([]libvirt.Domain(nil), client.domains...)
			beforeNetworks := append([]libvirt.Network(nil), client.networks...)
			beforePools := append([]libvirt.StoragePool(nil), client.pools...)
			if err := checkStorageNamespace(client, "owned", nil); err == nil {
				t.Fatal("accepted an existing namespace")
			}
			if !reflect.DeepEqual(beforeDomains, client.domains) || !reflect.DeepEqual(beforeNetworks, client.networks) || !reflect.DeepEqual(beforePools, client.pools) || client.deleted {
				t.Fatal("preflight mutated existing resources")
			}
			client = &storageTestClient{failure: kind}
			if err := checkStorageNamespace(client, "owned", nil); !errors.Is(err, storagePermissionError) {
				t.Fatalf("read failure was treated as absence: %v", err)
			}
		})
	}
}

func TestCustomStorageDeletionRejectsMismatchAndBackendFailure(t *testing.T) {
	root := storageTestRoot(t)
	target := filepath.Join(root, "owned")
	if err := os.Mkdir(target, 0755); err != nil {
		t.Fatal(err)
	}
	pool := libvirt.StoragePool{Name: "owned-pool"}
	for _, failure := range []string{"mismatch", "xml", "delete"} {
		t.Run(failure, func(t *testing.T) {
			path := target
			if failure == "mismatch" {
				path = filepath.Join(root, "foreign")
			}
			xml, err := newPool(pool.Name, path).asXml()
			if err != nil {
				t.Fatal(err)
			}
			client := &storageTestClient{
				domains:  []libvirt.Domain{{Name: "owned-vm-0"}},
				networks: []libvirt.Network{{Name: "owned-network"}},
				pools:    []libvirt.StoragePool{pool},
				xml:      xml, failure: failure, target: target,
			}
			if failure != "delete" {
				if err := checkStorageNamespace(client, "owned", map[string]string{pool.Name: target}); err == nil {
					t.Fatal("cleanup preflight accepted an unqualified pool")
				}
			}
			if err := deleteStorageDirectory(client, pool, target); err == nil {
				t.Fatal("accepted an unsafe or failed deletion")
			} else if failure != "mismatch" && !errors.Is(err, storagePermissionError) {
				t.Fatalf("backend error lost: %v", err)
			}

			if client.deleted {
				t.Fatal("failed guard deleted storage")
			}
			if _, err := os.Stat(target); err != nil {
				t.Fatalf("failed deletion modified storage: %v", err)
			}
		})
	}
}

func TestCustomStorageCleanupMakesNamespaceReusable(t *testing.T) {
	root := storageTestRoot(t)
	target := filepath.Join(root, "owned")
	if err := os.Mkdir(target, 0755); err != nil {
		t.Fatal(err)
	}
	config := VirtDeployConfig{Namespace: "owned", StorageDirectory: root}
	if _, _, err := config.storagePoolPaths(true); err == nil {
		t.Fatal("existing target was adopted")
	}
	pool := libvirt.StoragePool{Name: "owned-pool"}
	xml, err := newPool(pool.Name, target).asXml()
	if err != nil {
		t.Fatal(err)
	}
	client := &storageTestClient{pools: []libvirt.StoragePool{pool}, xml: xml, target: target}
	if err := checkStorageNamespace(client, "owned", map[string]string{pool.Name: target}); err != nil {
		t.Fatal(err)
	}
	if err := deleteStorageDirectory(client, pool, target); err != nil {
		t.Fatal(err)
	}
	if _, _, err := config.storagePoolPaths(true); err != nil {
		t.Fatalf("native directory removal did not permit recreation: %v", err)
	}
}

func TestCustomStorageDeletionRejectsSymlink(t *testing.T) {
	root := storageTestRoot(t)
	foreign := filepath.Join(root, "foreign")
	if err := os.Mkdir(foreign, 0755); err != nil {
		t.Fatal(err)
	}
	target := filepath.Join(root, "owned")
	if err := os.Symlink(foreign, target); err != nil {
		t.Fatal(err)
	}
	pool := libvirt.StoragePool{Name: "owned-pool"}
	xml, err := newPool(pool.Name, target).asXml()
	if err != nil {
		t.Fatal(err)
	}
	client := &storageTestClient{xml: xml, target: target}
	if err := deleteStorageDirectory(client, pool, target); err == nil {
		t.Fatal("accepted a symlink target")
	}
	if client.deleted {
		t.Fatal("symlink target passed deletion guard")
	}
}

func TestCustomStorageCleanupRejectsOrphanDirectory(t *testing.T) {
	root := storageTestRoot(t)
	target := filepath.Join(root, "owned")
	if err := os.Mkdir(target, 0755); err != nil {
		t.Fatal(err)
	}
	client := &storageTestClient{}
	if err := checkStorageNamespace(client, "owned", map[string]string{"owned-pool": target}); err == nil {
		t.Fatal("adopted a directory without live pool ownership")
	}
	if client.deleted {
		t.Fatal("orphan directory was deleted")
	}
}
