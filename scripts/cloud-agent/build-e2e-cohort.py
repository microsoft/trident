#!/usr/bin/env python3
"""Build the initial host-installation cohort without producer artifact downloads."""

import argparse
import copy
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import re
import signal
import shutil
import subprocess
import tarfile
import tempfile
import traceback
import yaml

ROOT = Path(__file__).resolve().parents[2]
CORE = "mcr.microsoft.com/azurelinux/base/core"
CONTEXT_GUARD_MARKER = "TRIDENT_CONTEXT_EXCLUDED_OUTPUT_PRESENT"
CONTEXT_GUARD_EXIT = 42
spec = importlib.util.spec_from_file_location(
    "functional", Path(__file__).with_name("run-functional.py")
)
functional = importlib.util.module_from_spec(spec)
spec.loader.exec_module(functional)


def parse_cosi_metadata(path):
    with tarfile.open(path, "r:*") as archive:
        members = [member for member in archive if member.name == "metadata.json"]
        if len(members) != 1 or not members[0].isfile():
            raise RuntimeError(f"Expected one regular COSI metadata entry: {path}")
        if members[0].size > 4 * 1024 * 1024:
            raise RuntimeError(f"COSI metadata exceeds the bounded reader: {path}")
        return json.load(archive.extractfile(members[0]))


def read_cosi_metadata(path):
    metadata = parse_cosi_metadata(path)
    verify_cosi_identities(metadata, path)
    return metadata


def verify_cosi_identities(metadata, subject):
    images = metadata["images"]
    if not images or not all(image.get("fsUuid") for image in images):
        raise RuntimeError(f"Missing COSI filesystem identities: {subject}")


def verify_clones(paths, version, release):
    metadata = [read_cosi_metadata(path) for path in paths]
    verify_clone_metadata(metadata, version, release)
    return metadata


def verify_clone_metadata(metadata, version, release):
    duplicates = clone_duplicate_identities(metadata)
    if duplicates:
        raise RuntimeError(
            f"COSI clones share filesystem UUIDs: {json.dumps(duplicates, sort_keys=True)}"
        )
    if metadata[0]["osRelease"] != metadata[1]["osRelease"]:
        raise RuntimeError("COSI clones have different OS release or variant")
    if metadata[0]["osPackages"] != metadata[1]["osPackages"]:
        raise RuntimeError("COSI clones have different package cohorts")
    for clone in metadata:
        service = [
            package
            for package in clone["osPackages"]
            if package["name"] == "trident-service"
        ]
        if (
            len(service) != 1
            or service[0]["version"] != version
            or service[0]["release"] != release
        ):
            raise RuntimeError(
                "Host COSI clone lacks the exact candidate Trident service"
            )


def clone_duplicate_identities(metadata):
    if len(metadata) != 2:
        raise RuntimeError("Host installation requires two real COSI clones")
    for index, clone in enumerate(metadata):
        verify_cosi_identities(clone, f"clone {index}")
    common = {image["fsUuid"] for image in metadata[0]["images"]} & {
        image["fsUuid"] for image in metadata[1]["images"]
    }
    return [
        {
            "cloneIndex": index,
            "mountPoint": image.get("mountPoint"),
            "fsType": image.get("fsType"),
            "fsUuid": image["fsUuid"],
        }
        for index, clone in enumerate(metadata)
        for image in clone["images"]
        if image["fsUuid"] in common
    ]


def save_record(reports, record):
    stream = tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=reports, prefix=".cohort-", delete=False
    )
    temporary = Path(stream.name)
    try:
        with stream:
            json.dump(record, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(reports / "cohort.json")
    finally:
        temporary.unlink(missing_ok=True)


def validate_owned_paths(reports, output):
    run = os.environ["GITHUB_RUN_ID"]
    attempt = os.environ["GITHUB_RUN_ATTEMPT"]
    if not re.fullmatch(r"[0-9]+", run) or not re.fullmatch(r"[0-9]+", attempt):
        raise RuntimeError("Invalid run identity")
    data = Path(f"/mnt/storage/trident-e2e-{run}-{attempt}")
    if reports != data / "reports" or output != data / "cohort":
        raise RuntimeError("Cohort and reports must belong to this exact run")
    if data.resolve(strict=True) != data or not data.is_dir():
        raise RuntimeError("Run data must be an existing canonical directory")
    if (
        data.stat().st_uid != os.geteuid()
        or data.stat().st_dev == Path("/").stat().st_dev
    ):
        raise RuntimeError("Run data must be owned and reside on the data disk")
    for path in (reports, output):
        if path.is_symlink():
            raise RuntimeError(f"Unexpected run output symlink: {path}")
    return data


def container_ids():
    ids = functional.command(
        "docker", "ps", "--all", "--quiet", "--no-trunc", capture=True
    ).split()
    if any(not re.fullmatch(r"[0-9a-f]{64}", identity) for identity in ids):
        raise RuntimeError("Invalid Docker inventory")
    return ids


def require_fresh_rpm_repository():
    repository = Path("bin/RPMS")
    if repository.exists() or repository.is_symlink():
        raise RuntimeError("Refusing a pre-existing candidate RPM repository")


def owned_container(container, record, output):
    image = container["Config"]["Image"]
    if image == record.get("contextProbeImage"):
        return container["Name"] == "/" + record["contextProbeName"] and container[
            "Id"
        ] == record.get("contextProbeContainer")
    if image == record.get("builderImage"):
        return container["Name"] == "/" + record["builderContainerName"]
    if image == record.get("packagerImage"):
        return container["Id"] == record.get("packagingContainer")
    if image == record.get("inputs", {}).get("customizer"):
        args = container["Config"]["Cmd"]
        if args.count("--output-image-file") != 1:
            return False
        index = args.index("--output-image-file")
        if index + 1 >= len(args):
            return False
        expected = {
            str(
                PurePosixPath("/host") / PurePosixPath(path.as_posix()).relative_to("/")
            )
            for path in (
                output.parent / "policy-baseline/trident-container-testimage.cosi",
                output / "trident-installer/trident-installer.iso",
                output / "trident-testimage/trident-testimage_0.cosi",
                output / "trident-testimage/trident-testimage_1.cosi",
            )
        }
        return args[index + 1] in expected
    return False


def cleanup_containers(record, output):
    ids = container_ids()
    definitions = (
        json.loads(functional.command("docker", "inspect", *ids, capture=True))
        if ids
        else []
    )
    if {item["Id"] for item in definitions} != set(ids):
        raise RuntimeError("Docker inspection did not match inventory")
    if any(not owned_container(item, record, output) for item in definitions):
        raise RuntimeError("Unexpected container preserved; refusing cohort teardown")
    record["cleanupContainerIds"] = ids
    for item in definitions:
        if item["State"]["Running"]:
            functional.command("docker", "stop", "--time", "600", item["Id"])
        if item["Id"] in container_ids():
            functional.command("docker", "rm", "--", item["Id"])
    if container_ids():
        raise RuntimeError("Cohort container inventory was not restored")
    record["containerCleanup"] = "passed"


def verify_build_context(reports, core, record):
    context = reports.parent / "context-probe"
    context.mkdir(mode=0o700)
    for name in ("target", "artifacts", "bin", "crates", "proto"):
        (context / name).mkdir()
        (context / name / "context-marker").write_text("owned context fixture\n")
    (context / "bin/trident").write_text("required packaging binary fixture\n")
    for name in (".dockerignore", "Cargo.toml", "Cargo.lock"):
        (context / name).write_bytes((ROOT / name).read_bytes())
    dockerfile = context / "Dockerfile"
    dockerfile.write_text(
        f"FROM {core}\n"
        "COPY bin/trident /context-bin\n"
        "RUN --mount=type=bind,source=.,target=/src "
        "if test -e /src/target || test -e /src/artifacts; then "
        f"echo {CONTEXT_GUARD_MARKER}; exit {CONTEXT_GUARD_EXIT}; fi; "
        "test -f /src/Cargo.toml && test -f /src/Cargo.lock "
        "&& test -d /src/crates && test -d /src/proto && test -f /src/bin/trident\n"
        'CMD ["/bin/sh"]\n'
    )
    identity = f"{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"
    tag = f"trident-b3-context-probe:{identity}"
    record.update(
        contextProbeImage=tag, contextProbeName=f"trident-b3-context-{identity}"
    )
    present = {name: (ROOT / name).is_dir() for name in ("target", "artifacts")}
    ignore = context / ".dockerignore"
    ignored = ignore.read_bytes()
    try:
        ignore.write_bytes(b"")
        try:
            functional.command(
                "docker",
                "build",
                "--progress",
                "plain",
                "--file",
                dockerfile,
                context,
                capture=True,
                capture_errors=True,
            )
        except subprocess.CalledProcessError as error:
            if (
                not isinstance(error.output, str)
                or CONTEXT_GUARD_MARKER not in error.output
                or f"exit code: {CONTEXT_GUARD_EXIT}" not in error.output
            ):
                raise
            (reports / "docker-context-negative.log").write_text(error.output)
        else:
            raise RuntimeError("Docker context negative guard unexpectedly succeeded")
    finally:
        ignore.write_bytes(ignored)
    output = functional.command(
        "docker",
        "build",
        "--progress",
        "plain",
        "--tag",
        tag,
        "--file",
        dockerfile,
        context,
        capture=True,
        capture_errors=True,
    )
    (reports / "docker-context.log").write_text(output)
    container = functional.command(
        "docker",
        "create",
        "--name",
        record["contextProbeName"],
        tag,
        capture=True,
    ).strip()
    if not re.fullmatch(r"[0-9a-f]{64}", container):
        raise RuntimeError("Invalid owned context probe container identity")
    record["contextProbeContainer"] = container
    exported = reports / "docker-context-retained-bin.txt"
    functional.command("docker", "cp", f"{container}:/context-bin", exported)
    if functional.digest(exported) != functional.digest(context / "bin/trident"):
        raise RuntimeError("Native Docker context changed the required binary fixture")
    functional.command("docker", "rm", "--", container)
    record["dockerContext"] = {
        "status": "passed",
        "negativeControl": "excluded-output-sentinels-rejected",
        "sourceOutputsPresent": present,
        "dockerfileSha256": functional.digest(dockerfile),
        "ignoreSha256": functional.digest(ROOT / ".dockerignore"),
        "exportedBinSha256": functional.digest(exported),
        "dockerRoot": functional.command(
            "docker", "info", "--format", "{{.DockerRootDir}}", capture=True
        ).strip(),
    }


def image_identity(image):
    command = functional.command
    identity = command(
        "docker", "image", "inspect", image, "--format", "{{.Id}}", capture=True
    ).strip()
    layers = json.loads(
        command(
            "docker",
            "image",
            "inspect",
            image,
            "--format",
            "{{json .RootFS.Layers}}",
            capture=True,
        )
    )
    if (
        not re.fullmatch(r"sha256:[0-9a-f]{64}", identity)
        or not isinstance(layers, list)
        or not layers
        or any(
            not isinstance(layer, str)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", layer)
            for layer in layers
        )
    ):
        raise RuntimeError(f"Invalid Docker image identity or layers: {image}")
    labels = json.loads(
        command(
            "docker",
            "image",
            "inspect",
            image,
            "--format",
            "{{json .Config.Labels}}",
            capture=True,
        )
    )
    if labels is not None and not isinstance(labels, dict):
        raise RuntimeError(f"Invalid Docker image labels: {image}")
    return {"id": identity, "layers": layers, "labels": labels}


def builder_identity(image, expected_labels):
    identity = image_identity(image)
    labels = identity["labels"]
    if not isinstance(labels, dict) or any(
        labels.get(name) != value for name, value in expected_labels.items()
    ):
        raise RuntimeError("Candidate builder provenance labels do not match")
    return identity


def build(reports, output, record, phase="all"):
    command = functional.command
    candidate = command("git", "rev-parse", "HEAD", capture=True).strip()
    if command("git", "status", "--porcelain", capture=True).strip():
        raise RuntimeError("Cohort requires a clean exact-candidate checkout")
    reports.mkdir(exist_ok=True)

    def save():
        save_record(reports, record)

    if phase == "images":
        previous = json.loads((reports / "cohort.json").read_text())
        if (
            previous["candidate"] != candidate
            or previous["runId"] != os.environ["GITHUB_RUN_ID"]
            or previous["runAttempt"] != os.environ["GITHUB_RUN_ATTEMPT"]
            or previous["status"] != "rpms-built"
            or previous["exitCode"] != 0
            or previous["containerCleanup"] != "passed"
            or previous["images"]
            or previous.get("basePolicyAdmission", {}).get("status") != "passed"
            or previous["basePolicyAdmission"]["baseSha256"]
            != previous["inputs"]["baseSha256"]
            or not output.is_dir()
            or any(output.iterdir())
        ):
            raise RuntimeError(
                "Image phase requires this run's successful fresh RPM phase"
            )
        expected_rpms = previous["rpmSha256"]
        if not expected_rpms or {
            str(path) for path in Path("bin/RPMS").rglob("*.rpm")
        } != set(expected_rpms):
            raise RuntimeError("Candidate RPM inventory changed between phases")
        for path, sha in {**previous["recipes"], **expected_rpms}.items():
            if functional.digest(path) != sha:
                raise RuntimeError(
                    f"Candidate build input changed between phases: {path}"
                )
        for name, sha in previous["binaries"].items():
            if functional.digest(Path("bin") / name) != sha:
                raise RuntimeError(f"Candidate binary changed between phases: {name}")
        if (
            functional.digest("artifacts/baremetal.vhdx")
            != previous["inputs"]["baseSha256"]
        ):
            raise RuntimeError("Pinned baremetal base changed between phases")
        record.update(previous)
        build_images(output, record, save)
        return
    require_fresh_rpm_repository()
    output.mkdir()
    record.update(
        candidate=candidate,
        status="building",
        images={},
        runId=os.environ["GITHUB_RUN_ID"],
        runAttempt=os.environ["GITHUB_RUN_ATTEMPT"],
    )
    record["recipes"] = {
        path: functional.digest(path)
        for path in (
            ".dockerignore",
            "tests/images/trident-installer/base/baseimg.yaml",
            "tests/images/trident-testimage/base/baseimg.yaml",
            "packaging/docker/Dockerfile.azl-builder",
            "packaging/docker/Dockerfile.azl",
            "packaging/rpm/trident.spec",
            "scripts/cloud-agent/image-policy-admission.sh",
            "scripts/cloud-agent/formatter-contract.sh",
            "scripts/cloud-agent/formatter-decision-fixture.c",
            "tests/images/trident-installer/base/files/installer-loop-diagnostics.sh",
        )
    }
    save()
    record["inputs"] = functional.prepare_image_inputs(reports)
    qualify_base_policy(output, record, save)
    command("docker", "pull", CORE + ":3.0")
    core = json.loads(
        command(
            "docker",
            "image",
            "inspect",
            CORE + ":3.0",
            "--format",
            "{{json .RepoDigests}}",
            capture=True,
        )
    )[0]
    if not re.fullmatch(re.escape(CORE) + r"@sha256:[0-9a-f]{64}", core):
        raise RuntimeError("Invalid Azure Linux builder digest")
    record["builderBase"] = core
    verify_build_context(reports, core, record)
    save()
    version = command("python3", "scripts/get-version.py", capture=True).strip()
    release = f"dev.{os.environ['GITHUB_RUN_ID']}.v{candidate[:12]}.azl3"
    record["rpmVersion"] = version
    record["rpmRelease"] = release
    builder = f"trident-b3-builder:{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"
    packager = f"trident-b3-packager:{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"
    container_name = f"trident-b3-build-{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"
    record.update(
        builderImage=builder,
        packagerImage=packager,
        builderContainerName=container_name,
    )
    save()
    for image in (builder, packager):
        if command("docker", "image", "ls", "--quiet", image, capture=True).strip():
            raise RuntimeError(f"Candidate image tag already exists: {image}")
    expected_labels = {
        "io.trident.source-revision": candidate,
        "io.trident.context-ignore-sha256": record["recipes"][".dockerignore"],
        "io.trident.toolchain-recipe-sha256": record["recipes"][
            "packaging/docker/Dockerfile.azl-builder"
        ],
        "io.trident.toolchain-base": core,
    }
    label_args = " ".join(
        f"--label {name}={value}" for name, value in expected_labels.items()
    )
    command(
        "make",
        "DISTRO=azl3",
        f"AZL_IMAGE={core}",
        f"BUILDER_IMAGE={builder}",
        f"BUILDER_IMAGE_LABEL_ARGS={label_args}",
        f"TRIDENT_PREVIEW_VERSION={release}",
        f"LOCAL_BUILD_TRIDENT_VERSION={version}-{release}",
        "builder-image",
        "go-tools",
    )
    base_identity = image_identity(core)
    built_identity = builder_identity(builder, expected_labels)
    if built_identity["layers"][: len(base_identity["layers"])] != (
        base_identity["layers"]
    ):
        raise RuntimeError("Candidate builder does not derive from the pinned core")
    for image, labels in (
        (core, expected_labels),
        (builder, {**expected_labels, "io.trident.source-revision": "0" * 40}),
    ):
        try:
            builder_identity(image, labels)
        except RuntimeError as error:
            if str(error) != "Candidate builder provenance labels do not match":
                raise
        else:
            raise RuntimeError("Native builder provenance negative control accepted")
    record["builderAdmission"] = {
        "freshImageTags": True,
        "missingLabelsRejected": True,
        "mismatchedSourceRejected": True,
    }
    record["builderImageIdentity"] = built_identity
    record["packagingBase"] = builder
    save()
    command(
        "docker",
        "run",
        "--rm",
        "--name",
        container_name,
        "-e",
        f"TRIDENT_VERSION={version}-{release}",
        "-v",
        f"{ROOT}:/work",
        "-w",
        "/work",
        builder,
        "cargo",
        "build",
        "--locked",
        "--target-dir",
        "target/azl3",
        "--release",
        "--features",
        "dangerous-options,grpc-preview",
        "-p",
        "trident",
        "-p",
        "trident-acl-agent",
        "-p",
        "installer",
    )
    for name in ("trident", "trident-acl-agent", "trident-installer"):
        source = Path("target/azl3/release") / name
        command("cp", "--", source, Path("bin") / name)
        record.setdefault("binaries", {})[name] = functional.digest(source)
    if builder_identity(builder, expected_labels) != built_identity:
        raise RuntimeError("Candidate builder identity changed before packaging")
    command(
        "docker",
        "build",
        "--tag",
        packager,
        "--build-arg",
        f"AZL_IMAGE={builder}",
        "--build-arg",
        f"TRIDENT_VERSION={version}-{release}",
        "--build-arg",
        f"RPM_VER={version}",
        "--build-arg",
        f"RPM_REL={release}",
        "-f",
        "packaging/docker/Dockerfile.azl",
        ".",
    )
    if builder_identity(builder, expected_labels) != built_identity:
        raise RuntimeError("Candidate builder identity changed during packaging")
    packaging_identity = image_identity(packager)
    if packaging_identity["layers"][: len(built_identity["layers"])] != (
        built_identity["layers"]
    ):
        raise RuntimeError("Packager does not share the exact candidate builder layers")
    record["packagerImageIdentity"] = packaging_identity
    save()
    container = command("docker", "create", packager, capture=True).strip()
    if not re.fullmatch(r"[0-9a-f]{64}", container):
        raise RuntimeError("Invalid owned packaging container identity")
    record["packagingContainer"] = container
    save()
    command(
        "docker",
        "cp",
        f"{container}:/work/trident-rpms.tar.gz",
        "bin/trident-rpms.tar.gz",
    )
    require_fresh_rpm_repository()
    command("tar", "-xf", "bin/trident-rpms.tar.gz", "-C", "bin")
    rpms = sorted(Path("bin/RPMS").rglob("*.rpm"))
    if not rpms:
        raise RuntimeError("Candidate packaging produced no RPMs")
    record["rpmSha256"] = {str(path): functional.digest(path) for path in rpms}
    record["rpmArchiveSha256"] = functional.digest("bin/trident-rpms.tar.gz")
    record["status"] = "rpms-built"
    save()
    if phase != "rpms":
        build_images(output, record, save)


def policy_script(directory):
    source = ROOT / "scripts/cloud-agent/image-policy-admission.sh"
    destination = directory / source.name
    shutil.copyfile(source, destination)
    return {"path": destination.name, "interpreter": "/bin/bash"}


def prepare_formatter_fixture(directory):
    source = ROOT / "scripts/cloud-agent/formatter-decision-fixture.c"
    header = Path("/usr/include/selinux/selinux.h")
    compiler = shutil.which("cc")
    result = {
        "status": "not-qualified",
        "scope": "formatter-only-injected-decisions",
        "sourceSha256": functional.digest(source),
        "loadedNullAcceptance": False,
    }
    if any(
        name in os.environ
        for name in (
            "LD_PRELOAD",
            "TRIDENT_FORMATTER_FIXTURE_ROOT",
            "TRIDENT_FORMATTER_FIXTURE_CASE",
        )
    ):
        result["reason"] = "inherited-injection-environment"
        return result
    if not compiler:
        result["reason"] = "existing-compiler-or-header-unavailable"
        return result
    try:
        if not header.is_file():
            result["reason"] = "existing-compiler-or-header-unavailable"
            return result
        compiler = Path(compiler).resolve(strict=True)
        result.update(
            compilerSha256=functional.digest(compiler),
            headerSha256=functional.digest(header),
        )
        target = functional.command(compiler, "-dumpmachine", capture=True).strip()
        result["compilerTarget"] = target
        result["compilerVersion"] = functional.command(
            compiler, "-dumpfullversion", capture=True
        ).strip()
        if target not in ("x86_64-linux-gnu", "x86_64-pc-linux-gnu"):
            result["reason"] = "unsupported-compiler-target"
            return result
        library = directory / "formatter-decision-fixture.so"
        functional.command(
            compiler,
            "-shared",
            "-fPIC",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-o",
            library,
            source,
        )
        if (
            functional.digest(compiler) != result["compilerSha256"]
            or functional.digest(header) != result["headerSha256"]
        ):
            result["reason"] = "compiler-or-header-changed-during-preflight"
            return result
        result.update(
            status="compiled-not-qualified",
            shimSha256=functional.digest(library),
            publicABI="libselinux-3.6-av-decision-24-byte-class16-vector32",
        )
    except subprocess.CalledProcessError as error:
        result.update(reason="compiler-or-header-ABI-failed", exitCode=error.returncode)
        return result
    except OSError as error:
        result.update(
            status="not-qualified",
            reason="compiler-or-header-unavailable",
            errno=error.errno,
        )
        result.pop("shimSha256", None)
        return result
    return result


def qualify_base_policy(output, record, save):
    directory = output.parent / "policy-baseline"
    directory.mkdir()
    build_directory = directory / "build"
    build_directory.mkdir()
    script = policy_script(directory)
    script["arguments"] = ["base"]
    query_source = (
        ROOT / "tests/images/trident-installer/base/files/installer-loop-diagnostics.sh"
    )
    query_script = directory / query_source.name
    shutil.copyfile(query_source, query_script)
    query_step = {
        "path": query_script.name,
        "interpreter": "/bin/bash",
        "arguments": ["query-contract", "stock"],
    }
    formatter = prepare_formatter_fixture(directory)
    print("formatter-fixture-preflight: " + json.dumps(formatter, sort_keys=True))
    steps = [query_step, script]
    definition = {"scripts": {"postCustomization": steps}}
    if formatter["status"] == "compiled-not-qualified":
        contract = ROOT / "scripts/cloud-agent/formatter-contract.sh"
        shutil.copyfile(contract, directory / contract.name)
        formatter["contractSha256"] = functional.digest(contract)
        definition["os"] = {
            "additionalFiles": [
                {
                    "source": "formatter-decision-fixture.so",
                    "destination": "/var/tmp/trident-formatter-fixture.so",
                },
                {
                    "source": query_script.name,
                    "destination": "/var/tmp/trident-formatter-diagnostics.sh",
                },
            ]
        }
        steps.insert(0, {"path": contract.name, "interpreter": "/bin/bash"})
    config = directory / "base-policy.yaml"
    config.write_text(yaml.safe_dump(definition))
    record["basePolicyAdmission"] = {
        "status": "building",
        "baseSha256": record["inputs"]["baseSha256"],
        "configSha256": functional.digest(config),
        "scriptSha256": functional.digest(directory / script["path"]),
        "queryScriptSha256": functional.digest(query_script),
        "formatterContract": formatter,
    }
    save()
    # This existing non-RPM definition provides a stock COSI probe, not a guest cohort.
    try:
        log = functional.command(
            "sudo",
            "env",
            f"TRIDENT_IMAGE_BUILD_DIRECTORY={build_directory}",
            f"TMPDIR={directory}",
            "python3",
            "tests/images/testimages.py",
            "build",
            "trident-container-testimage",
            "--config-file",
            config,
            "--no-download",
            "--force",
            "--container",
            record["inputs"]["customizer"],
            "--output-dir",
            directory,
            capture=True,
            capture_errors=True,
        )
        print(log, end="", flush=True)
    except subprocess.CalledProcessError as error:
        if error.output:
            print(error.output, end="", flush=True)
        record["basePolicyAdmission"]["status"] = "failed"
        if formatter["status"] == "compiled-not-qualified":
            formatter["status"] = "not-qualified"
            formatter["reason"] = "native-stock-contract-or-admission-failed"
        save()
        raise
    if formatter["status"] == "compiled-not-qualified":
        markers = re.findall(
            r"(?m)^.*formatter-contract-result: (\{[^\r\n]{1,256}\})\s*$", log
        )
        if len(markers) == 1:
            try:
                result = json.loads(markers[0])
            except json.JSONDecodeError:
                result = {}
            if (
                set(result) == {"status", "exitCode", "scope"}
                and result["scope"] == formatter["scope"]
                and type(result["exitCode"]) is int
                and (
                    result["status"] == "passed"
                    and result["exitCode"] == 0
                    or result["status"] == "not-qualified"
                    and 1 <= result["exitCode"] <= 255
                )
            ):
                formatter.update(result)
            else:
                formatter.update(status="not-qualified", reason="invalid-native-result")
        else:
            formatter.update(
                status="not-qualified", reason="missing-or-duplicate-native-result"
            )
    image = directory / "trident-container-testimage.cosi"
    metadata = parse_cosi_metadata(image)
    record["basePolicyAdmission"].update(
        metadata=metadata, probeSha256=functional.digest(image)
    )
    save()
    policies = [
        package
        for package in metadata["osPackages"]
        if package["name"] == "selinux-policy"
    ]
    if len(policies) != 1:
        raise RuntimeError(
            "Pinned base must contain exactly one SELinux policy package"
        )
    policy = policies[0]
    if not policy.get("version") or not policy.get("release"):
        raise RuntimeError("Pinned base policy package has no version or release")
    record["basePolicyAdmission"].update(
        status="passed", version=f'{policy["version"]}-{policy["release"]}'
    )
    save()


def derive_policy_config(name, directory, record):
    source = ROOT / "tests/images" / name / "base"
    if any(path.is_symlink() for path in source.rglob("*")):
        raise RuntimeError("Policy config source must not contain symlinks")
    shutil.copytree(source, directory)
    config_path = directory / "baseimg.yaml"
    config = yaml.safe_load(config_path.read_text())
    if name == "trident-installer":
        packages = config["os"]["packages"]["install"]
        for package in ("selinux-policy", "selinux-policy-devel"):
            if packages.count(package) != 1:
                raise RuntimeError(f"Unexpected installer policy recipe: {package}")
            packages.remove(package)
    script = policy_script(directory)
    arguments = [
        record["basePolicyAdmission"]["version"],
        f'{record["rpmVersion"]}-{record["rpmRelease"]}',
    ]
    scripts = config.setdefault("scripts", {})
    if name == "trident-installer":
        scripts.setdefault("finalizeCustomization", []).append(
            {
                "path": "files/installer-loop-diagnostics.sh",
                "interpreter": "/bin/bash",
                "arguments": ["query-contract", "installed"],
            }
        )
    for key, phase in (
        ("postCustomization", "candidate"),
        ("finalizeCustomization", "final"),
    ):
        step = copy.deepcopy(script)
        step["arguments"] = [phase, *arguments]
        scripts.setdefault(key, []).append(step)
    config_path.write_text(yaml.safe_dump(config, sort_keys=False))
    record.setdefault("derivedConfigs", {})[name] = {
        "sourceRecipeSha256": functional.digest(source / "baseimg.yaml"),
        "config": config,
        "files": {
            str(path.relative_to(directory)): functional.digest(path)
            for path in sorted(directory.rglob("*"))
            if path.is_file()
        },
    }
    return config_path


def build_images(output, record, save):
    command = functional.command
    record["status"] = "images-building"
    save()
    image_build = output.parent / "image-build"
    python_tmp = output.parent / "python-tmp"
    image_build.mkdir()
    python_tmp.mkdir()
    record["imageBuildDirectory"] = {
        "path": str(image_build),
        "stDev": image_build.stat().st_dev,
        "rootDev": Path("/").stat().st_dev,
    }
    save()
    for name, clones in (("trident-installer", 1), ("trident-testimage", 2)):
        destination = output / name
        config = derive_policy_config(name, image_build / f"{name}-config", record)
        save()
        command(
            "sudo",
            "env",
            f"TRIDENT_IMAGE_BUILD_DIRECTORY={image_build}",
            f"TMPDIR={python_tmp}",
            "python3",
            "tests/images/testimages.py",
            "build",
            name,
            "--config-file",
            config,
            "--no-download",
            "--force",
            "--clones",
            clones,
            *(("--serial-clones",) if clones > 1 else ()),
            "--container",
            record["inputs"]["customizer"],
            "--output-dir",
            destination,
        )
        paths = (
            [destination / f"{name}.iso"]
            if clones == 1
            else [destination / f"{name}_{index}.cosi" for index in range(clones)]
        )
        record["images"][name] = {str(path): functional.digest(path) for path in paths}
        if clones == 2:
            record["cloneMetadata"] = [parse_cosi_metadata(path) for path in paths]
            save()
            record["duplicateFilesystemIdentities"] = clone_duplicate_identities(
                record["cloneMetadata"]
            )
            save()
            verify_clone_metadata(
                record["cloneMetadata"], record["rpmVersion"], record["rpmRelease"]
            )
        save()
    record["status"] = "built"
    save()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--reports", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--phase", choices=("all", "rpms", "images"), default="all")
    args = parser.parse_args()
    os.chdir(ROOT)
    validate_owned_paths(args.reports, args.output)
    if container_ids():
        raise RuntimeError("Cohort admission requires a fresh container inventory")

    def interrupted(signum, _frame):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        process = functional.ACTIVE_COMMAND
        if process is not None and process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.communicate(timeout=600)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate()
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGINT, interrupted)
    record = {"status": "admitted"}
    exit_code = 0
    try:
        build(args.reports, args.output, record, phase=args.phase)
    except subprocess.CalledProcessError as error:
        traceback.print_exc()
        exit_code = (
            error.returncode if error.returncode >= 0 else 128 - error.returncode
        )
    except SystemExit as error:
        exit_code = error.code
    finally:
        try:
            cleanup_containers(record, args.output)
        except (
            RuntimeError,
            OSError,
            subprocess.CalledProcessError,
            json.JSONDecodeError,
        ):
            traceback.print_exc()
            record["containerCleanup"] = "failed"
            exit_code = exit_code or 1
        if args.reports.is_dir():
            record["exitCode"] = (
                exit_code
                if record["status"] in ("built", "rpms-built")
                else (exit_code or 1)
            )
            save_record(args.reports, record)
    raise SystemExit(exit_code)


if __name__ == "__main__":
    main()
