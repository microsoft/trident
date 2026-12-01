import argparse
import json
import logging
from pathlib import Path

import yaml

from scenario_metadata import (
    execution_secure_boot,
    installer_iso_name,
    select_executions,
)

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("read_target_configurations")


def main():
    parser = argparse.ArgumentParser(
        description="Select scheduled E2E configurations intersected with distro eligibility."
    )
    parser.add_argument("-c", "--configurations", type=Path, required=True)
    parser.add_argument(
        "-e", "--env", choices=["virtualMachine", "bareMetal"], required=True
    )
    parser.add_argument("-p", "--purpose", required=True)
    parser.add_argument(
        "-r", "--runtimeEnv", choices=["host", "container"], required=True
    )
    parser.add_argument("--distro", choices=["azl3", "azl4"])
    parser.add_argument("--skipEncryptionTests", action="store_true")
    parser.add_argument("--matrix-name", required=True)
    args = parser.parse_args()
    configurations = args.configurations.absolute()
    legacy_distro_path = configurations.name == "target-configurations-azl4.yaml"
    if legacy_distro_path:
        configurations = configurations.with_name("target-configurations.yaml")
        log.warning(
            "Use the canonical schedule with --distro azl4; the old filename is only a compatibility alias."
        )
    distro = args.distro or ("azl4" if legacy_distro_path else "azl3")
    records = select_executions(
        configurations, args.env, args.runtimeEnv, args.purpose, distro
    )
    if args.skipEncryptionTests:
        selected = []
        for record in records:
            path = (
                configurations.parent
                / "trident_configurations"
                / record.configuration
                / "trident-config.yaml"
            )
            with path.open() as stream:
                config = yaml.safe_load(stream)
            if config.get("storage", {}).get("encryption", {}):
                log.info("Skipping encrypted configuration %s", record.configuration)
            else:
                selected.append(record)
        records = selected
    matrix = {
        record.name: {
            "configuration": record.configuration,
            "distro": record.distro,
            "executionName": record.name,
            "executionSecureBoot": str(
                execution_secure_boot(record.configuration, record.distro)
            ).lower(),
            "installerISOName": installer_iso_name(
                record.configuration, record.runtime, record.distro
            ),
        }
        for record in records
    }
    log.info("Matrix:\n%s", json.dumps(matrix, indent=4))
    print(
        f"##vso[task.setvariable variable={args.matrix_name};isOutput=true]{json.dumps(matrix)}"
    )


if __name__ == "__main__":
    main()
