"""Mocked storage-selection tests, outside real functional-test collection."""

import argparse
import importlib
import json
import subprocess
import sys

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

# Import only the existing fixture module and its mock helpers. Do not expose
# its test functions or pytest fixtures as globals in this module.
TESTS_DIR = str(Path(__file__).resolve().parents[2] / "tests")
sys.path.insert(0, TESTS_DIR)
try:
    fixtures = importlib.import_module("functional_tests.test_fixtures")
finally:
    sys.path.pop(0)

conftest = fixtures.conftest
setup = fixtures.test_setup


def test_storage_option_defaults_and_exact_selection():
    parser = argparse.ArgumentParser()
    conftest.pytest_addoption(SimpleNamespace(addoption=parser.add_argument))
    assert parser.parse_args([]).virtdeploy_storage_directory is None
    selected = parser.parse_args(
        ["--virtdeploy-storage-directory", "/mnt/storage/guest-storage"]
    )
    assert selected.virtdeploy_storage_directory == "/mnt/storage/guest-storage"


@pytest.mark.parametrize("selected", [False, True])
@pytest.mark.parametrize("storage_selection", [None, "", "explicit"])
def test_creation_forwards_and_caches_storage(
    monkeypatch, tmp_path, selected, storage_selection
):
    storage = str(tmp_path) if storage_selection == "explicit" else storage_selection
    options = {"--virtdeploy-storage-directory": storage}
    if selected:
        options.update(
            {
                "--virtdeploy-namespace": "functional-run",
                "--virtdeploy-network": "192.0.2.0/24",
                "--functional-base-image": "./image.qcow2",
            }
        )
    request, cache = fixtures.make_request(options)
    image = conftest.functional_base_image.__wrapped__(request)
    namespace = fixtures.namespace(request, reuse=False)

    def create(cmd, **kwargs):
        assert cmd[:3] == [
            conftest.TRIDENT_REPO_DIR_PATH / "bin" / "virtdeploy",
            "create-one",
            "-J",
        ]
        if storage:
            assert cmd[cmd.index("--storage-directory") + 1] == storage
        else:
            assert "--storage-directory" not in cmd
        return SimpleNamespace(
            stdout=json.dumps(
                {"vms": [{"name": f"{namespace}-vm-0", "ip": "192.0.2.2"}]}
            )
        )

    monkeypatch.setattr(setup, "trident_runcmd", create)
    start = MagicMock()
    online = MagicMock()
    monkeypatch.setattr(setup.subprocess, "run", start)
    monkeypatch.setattr(setup, "wait_online", online)
    known_hosts = tmp_path / "known_hosts"
    setup.test_create_vm(request, known_hosts, "public-key", image, namespace)
    start.assert_called_once_with(["virsh", "start", f"{namespace}-vm-0"], check=True)
    online.assert_called_once_with("192.0.2.2", known_hosts, timeout=60)
    assert cache == {
        conftest.VM_SSH_NODE_CACHE_KEY: "192.0.2.2",
        conftest.VM_NAMESPACE_CACHE_KEY: namespace,
        conftest.VM_NETWORK_CACHE_KEY: options.get(
            "--virtdeploy-network", conftest.FT_NETWORK
        ),
        conftest.VM_BASE_IMAGE_CACHE_KEY: str(image),
        conftest.VM_STORAGE_DIRECTORY_CACHE_KEY: storage or None,
    }
    assert fixtures.namespace(request) == namespace


@pytest.mark.parametrize(
    "cached,selected,legacy",
    [
        (None, "/mnt/storage/new", True),
        (None, "/mnt/storage/new", False),
        ("/mnt/storage/old", "/mnt/storage/new", False),
        ("/mnt/storage/old", None, False),
        ("/mnt/storage/old", "", False),
        ("/mnt/storage/old", "/mnt/storage/old/", False),
    ],
)
def test_storage_reuse_mismatch_does_not_create_or_mutate(
    monkeypatch, cached, selected, legacy
):
    metadata = fixtures.environment()
    if legacy:
        metadata = {conftest.VM_SSH_NODE_CACHE_KEY: "192.0.2.2"}
    else:
        metadata[conftest.VM_STORAGE_DIRECTORY_CACHE_KEY] = cached
    options = {"--reuse-environment": True}
    if selected is not None:
        options["--virtdeploy-storage-directory"] = selected
    request, cache = fixtures.make_request(options, metadata)
    create = MagicMock()
    start = MagicMock()
    online = MagicMock()
    clean = MagicMock()
    node = MagicMock()
    monkeypatch.setattr(setup, "create_vm", create)
    monkeypatch.setattr(setup.subprocess, "run", start)
    monkeypatch.setattr(setup, "wait_online", online)
    monkeypatch.setattr(conftest, "trident_runcmd", clean)
    monkeypatch.setattr(conftest, "SshNode", node)
    with pytest.raises(pytest.fail.Exception, match="--virtdeploy-storage-directory"):
        setup.test_create_vm(
            request,
            Path("known_hosts"),
            "public-key",
            Path("image.qcow2"),
            fixtures.namespace(request),
        )
    create.assert_not_called()
    start.assert_not_called()
    online.assert_not_called()
    clean.assert_not_called()
    node.assert_not_called()
    assert cache == metadata


def test_matching_storage_reuse_does_not_create_or_mutate(monkeypatch):
    storage = "/mnt/storage/guest-storage"
    metadata = fixtures.environment()
    metadata[conftest.VM_STORAGE_DIRECTORY_CACHE_KEY] = storage
    request, cache = fixtures.make_request(
        {"--reuse-environment": True, "--virtdeploy-storage-directory": storage},
        metadata,
    )
    create = MagicMock()
    monkeypatch.setattr(setup, "create_vm", create)
    setup.test_create_vm(
        request,
        Path("known_hosts"),
        "public-key",
        Path("image.qcow2"),
        fixtures.namespace(request),
    )
    create.assert_not_called()
    assert cache == metadata


def test_empty_storage_preserves_legacy_reuse(caplog):
    metadata = {conftest.VM_SSH_NODE_CACHE_KEY: "192.0.2.2"}
    request, cache = fixtures.make_request(
        {"--virtdeploy-storage-directory": ""}, metadata
    )
    assert fixtures.namespace(request) == "virtdeploy"
    assert "Legacy VM cache has no namespace metadata" in caplog.text
    assert cache == metadata


def test_storage_reuse_requires_namespace_even_when_storage_matches():
    metadata = fixtures.environment()
    metadata[conftest.VM_STORAGE_DIRECTORY_CACHE_KEY] = "/mnt/storage/guest-storage"
    del metadata[conftest.VM_NAMESPACE_CACHE_KEY]
    request, cache = fixtures.make_request(
        {"--virtdeploy-storage-directory": "/mnt/storage/guest-storage"}, metadata
    )
    with pytest.raises(pytest.fail.Exception, match="No cached VM namespace"):
        fixtures.namespace(request)
    assert cache == metadata


@pytest.mark.parametrize("failure", ["create", "start", "online"])
def test_failed_creation_clears_stale_storage(monkeypatch, tmp_path, failure):
    metadata = fixtures.environment()
    metadata[conftest.VM_STORAGE_DIRECTORY_CACHE_KEY] = "/mnt/storage/old"
    request, cache = fixtures.make_request(cache=metadata)
    create = MagicMock(return_value={"name": "run-vm-0", "ip": "192.0.2.2"})
    start = MagicMock()
    online = MagicMock()
    {"create": create, "start": start, "online": online}[failure].side_effect = (
        RuntimeError(failure)
    )
    monkeypatch.setattr(setup, "create_vm", create)
    monkeypatch.setattr(setup.subprocess, "run", start)
    monkeypatch.setattr(setup, "wait_online", online)
    with pytest.raises(RuntimeError, match=failure):
        setup.test_create_vm(
            request, tmp_path / "known_hosts", "public-key", Path("image.qcow2"), "run"
        )
    assert all(value is None for value in cache.values())


@pytest.mark.parametrize(
    "keep,fail_cleanup", [(False, False), (False, True), (True, False)]
)
@pytest.mark.parametrize(
    "cached_storage,selected_storage",
    [
        ("/mnt/storage/guest-storage", "/mnt/storage/guest-storage"),
        ("/mnt/storage/created", "/mnt/storage/other"),
        (None, None),
        (None, ""),
        (None, "/mnt/storage/other"),
        ("missing", "/mnt/storage/guest-storage"),
        ("missing", None),
    ],
)
def test_storage_cleanup_and_retention(
    monkeypatch, keep, fail_cleanup, cached_storage, selected_storage
):
    metadata = fixtures.environment()
    if cached_storage == "missing":
        del metadata[conftest.VM_STORAGE_DIRECTORY_CACHE_KEY]
        storage = selected_storage
    else:
        metadata[conftest.VM_STORAGE_DIRECTORY_CACHE_KEY] = cached_storage
        storage = cached_storage
    request, cache = fixtures.make_request(
        {
            "--keep-environment": keep,
            "--virtdeploy-storage-directory": selected_storage,
        },
        metadata,
    )
    node = MagicMock()
    coverage = MagicMock()
    run = MagicMock()
    if fail_cleanup:
        run.side_effect = subprocess.CalledProcessError(1, "virtdeploy clean")
    monkeypatch.setattr(conftest, "SshNode", node)
    monkeypatch.setattr(conftest, "fetch_code_coverage", coverage)
    monkeypatch.setattr(conftest, "trident_runcmd", run)
    fixture = conftest.vm.__wrapped__(
        request, Path("id_rsa.pub"), Path("known_hosts"), "functional-run"
    )
    assert next(fixture) is node.return_value
    with pytest.raises(
        subprocess.CalledProcessError if fail_cleanup else StopIteration
    ):
        next(fixture)
    coverage.assert_called_once_with(node.return_value)
    if keep:
        run.assert_not_called()
    else:
        expected = [
            conftest.TRIDENT_REPO_DIR_PATH / "bin" / "virtdeploy",
            "clean",
            "--namespace",
            "functional-run",
        ]
        if storage:
            expected.extend(["--storage-directory", storage])
        run.assert_called_once_with(expected)
    assert cache == (
        metadata if keep or fail_cleanup else dict.fromkeys(fixtures.environment())
    )
