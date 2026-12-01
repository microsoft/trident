import argparse
from pathlib import Path
import sys
import yaml
import json
import logging

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("read_target_configurations")


def installer_iso_name(configuration, runtime, distro):
    if distro not in ("azl3", "azl4"):
        raise ValueError(f"Unsupported installer distro: {distro}")
    if configuration in ("split", "split-azl4"):
        if runtime != "host":
            raise ValueError("Split installers support host runtime only")
        name = "trident-split-installer"
    elif runtime == "container":
        name = "trident-container-installer"
    elif runtime == "host":
        name = "trident-installer"
    else:
        raise ValueError(f"Unsupported installer runtime: {runtime}")
    if distro == "azl3":
        return name
    if configuration in ("split", "split-azl4"):
        return "trident-split-installer-azl4"
    return "trident-container-azl4-installer" if runtime == "container" else "trident-azl4-installer"


def execution_secure_boot(configuration, distro):
    return not (distro == "azl4" and configuration in ("root-verity", "root-verity-azl4"))


def main():
    parser = argparse.ArgumentParser(
        description="Reads a YAML file containing target configurations, "
        "selects the configurations based on the deployment environment, "
        "the build purpose, and the runtime environment of trident, and returns the "
        "configurations formatted into a matrix to define the pipeline jobs."
    )
    parser.add_argument(
        "-c",
        "--configurations",
        type=Path,
        required=True,
        help="File path to the YAML that contains the configurations for the E2E testing.",
    )
    parser.add_argument(
        "-e",
        "--env",
        type=str,
        required=True,
        choices=["virtualMachine", "bareMetal"],
        help="Deployment environment that will be used.",
    )
    parser.add_argument(
        "-p",
        "--purpose",
        type=str,
        required=True,
        help="The purpose of the build pipeline which influences the tests for E2E testing.",
    )
    parser.add_argument(
        "-r",
        "--runtimeEnv",
        type=str,
        required=True,
        choices=["host", "container"],
        help="The runtime environment of Trident (e.g., host or container).",
    )
    parser.add_argument(
        "--skipEncryptionTests",
        action="store_true",
        help="Whether to skip encryption tests.",
    )
    parser.add_argument(
        "--matrix-name",
        type=str,
        required=True,
        help="Name of the ADO variable to write the matrix to.",
    )
    parser.add_argument("--distro", choices=["azl3", "azl4"], default="azl3")
    args = parser.parse_args()

    log.info(
        f"Reading target configurations from '{args.configurations}' for '{args.env}' "
        f"with purpose '{args.purpose}' and runtime environment '{args.runtimeEnv}'."
    )

    configurations_file: Path = args.configurations.absolute()

    with open(configurations_file, "r") as file:
        target_configurations = yaml.safe_load(file)

    if args.env not in target_configurations:
        sys.exit(
            f"Deployment environment {args.env} not found in {args.configurations}."
        )
    elif args.runtimeEnv not in target_configurations[args.env]:
        sys.exit(
            f"Runtime environment {args.runtimeEnv} not found in {args.configurations} for {args.env}."
        )
    elif args.purpose not in target_configurations[args.env][args.runtimeEnv]:
        sys.exit(
            f"Build purpose {args.purpose} not found in {args.configurations} for {args.env} and {args.runtimeEnv}."
        )

    configurations = target_configurations[args.env][args.runtimeEnv][args.purpose]

    if args.skipEncryptionTests:
        log.info(f"Skipping encryption tests as per the argument --skipEncryptionTests")
        non_encryption_configurations = []
        for config in configurations:
            configurations_path = Path(configurations_file).parent
            config_path = (
                configurations_path
                / "trident_configurations"
                / config
                / "trident-config.yaml"
            )
            with open(config_path, "r") as config_file:
                config_as_yaml = yaml.safe_load(config_file)
                if config_as_yaml.get("storage", {}).get("encryption", {}):
                    log.info(
                        f"Found encryption enabled for configuration {config}, skipping this configuration"
                    )
                else:
                    non_encryption_configurations.append(config)
        configurations = non_encryption_configurations

    matrix = {
        name: {
            "configuration": name,
            "executionSecureBoot": str(execution_secure_boot(name, args.distro)).lower(),
            "installerISOName": installer_iso_name(name, args.runtimeEnv, args.distro),
        }
        for name in configurations
    }

    log.info(f"Matrix:\n{json.dumps(matrix, indent=4)}")

    print(
        f"##vso[task.setvariable variable={args.matrix_name};isOutput=true]{json.dumps(matrix)}"
    )


if __name__ == "__main__":
    main()
