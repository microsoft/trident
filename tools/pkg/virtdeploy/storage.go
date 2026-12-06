package virtdeploy

import (
	"fmt"
	"os"
	"path/filepath"
	"strconv"
	"strings"

	"github.com/digitalocean/go-libvirt"
	"libvirt.org/go/libvirtxml"
)

type storagePoolReader interface {
	StoragePoolGetXMLDesc(libvirt.StoragePool, libvirt.StorageXMLFlags) (string, error)
}

type storageNamespaceReader interface {
	storagePoolReader
	ConnectListAllDomains(int32, libvirt.ConnectListAllDomainsFlags) ([]libvirt.Domain, uint32, error)
	ConnectListAllNetworks(int32, libvirt.ConnectListAllNetworksFlags) ([]libvirt.Network, uint32, error)
	ConnectListAllStoragePools(int32, libvirt.ConnectListAllStoragePoolsFlags) ([]libvirt.StoragePool, uint32, error)
}

func checkStorageNamespace(client storageNamespaceReader, ns namespace, targets map[string]string) error {
	check := func(name string, owned bool) error {
		if ns.isInNamespace(name) && (targets == nil || !owned) {
			return fmt.Errorf("custom storage namespace is not unused or owned: %s", name)
		}
		return nil
	}
	domains, _, err := client.ConnectListAllDomains(1, libvirt.ConnectListDomainsActive|libvirt.ConnectListDomainsInactive)
	if err != nil {
		return fmt.Errorf("inspect custom storage domains: %w", err)
	}
	for _, domain := range domains {
		index, err := strconv.Atoi(strings.TrimPrefix(domain.Name, ns.String()+"-vm-"))
		if err := check(domain.Name, err == nil && index >= 0 && domain.Name == ns.vmName(index)); err != nil {
			return err
		}
	}
	networks, _, err := client.ConnectListAllNetworks(1, libvirt.ConnectListNetworksActive|libvirt.ConnectListNetworksInactive)
	if err != nil {
		return fmt.Errorf("inspect custom storage networks: %w", err)
	}
	for _, network := range networks {
		if err := check(network.Name, network.Name == ns.libvirtNetworkName()); err != nil {
			return err
		}
	}
	pools, _, err := client.ConnectListAllStoragePools(1, libvirt.ConnectListStoragePoolsActive|libvirt.ConnectListStoragePoolsInactive)
	if err != nil {
		return fmt.Errorf("inspect custom storage pools: %w", err)
	}
	found := make(map[string]bool)
	for _, pool := range pools {
		target, owned := targets[pool.Name]
		if err := check(pool.Name, owned); err != nil {
			return err
		}
		if owned {
			if err := checkPoolTarget(client, pool, target); err != nil {
				return err
			}
			found[pool.Name] = true
		}
	}
	for name, target := range targets {
		if _, err := os.Lstat(target); err == nil && !found[name] {
			return fmt.Errorf("custom storage directory has no owned pool: %s", target)
		} else if err != nil && !os.IsNotExist(err) {
			return fmt.Errorf("inspect custom storage directory: %w", err)
		}
	}
	return nil
}

type storageDirectoryClient interface {
	storagePoolReader
	StoragePoolDelete(libvirt.StoragePool, libvirt.StoragePoolDeleteFlags) error
}

func checkPoolTarget(client storagePoolReader, pool libvirt.StoragePool, target string) error {
	data, err := client.StoragePoolGetXMLDesc(pool, 0)
	if err != nil {
		return fmt.Errorf("inspect custom storage pool %s: %w", pool.Name, err)
	}
	var definition libvirtxml.StoragePool
	if err := definition.Unmarshal(data); err != nil {
		return fmt.Errorf("parse custom storage pool %s: %w", pool.Name, err)
	}
	if definition.Type != "dir" || definition.Name != pool.Name || definition.Target == nil || definition.Target.Path != target {
		return fmt.Errorf("custom storage pool target mismatch: %s", pool.Name)
	}
	parent := filepath.Dir(target)
	resolved, err := filepath.EvalSymlinks(parent)
	if err != nil {
		return fmt.Errorf("resolve custom storage pool parent %s: %w", parent, err)
	}
	if resolved != parent {
		return fmt.Errorf("custom storage pool parent is not canonical: %s", parent)
	}
	if info, err := os.Lstat(target); err == nil {
		if !info.IsDir() || info.Mode()&os.ModeSymlink != 0 {
			return fmt.Errorf("custom storage pool directory is unsafe: %s", target)
		}
	} else if !os.IsNotExist(err) {
		return fmt.Errorf("inspect custom storage pool directory: %w", err)
	}
	return nil
}

func deleteStorageDirectory(client storageDirectoryClient, pool libvirt.StoragePool, target string) error {
	if err := checkPoolTarget(client, pool, target); err != nil {
		return err
	}
	if err := client.StoragePoolDelete(pool, 0); err != nil {
		return fmt.Errorf("delete custom storage directory %s: %w", target, err)
	}
	return nil
}
