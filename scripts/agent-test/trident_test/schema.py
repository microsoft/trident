"""A small JSON Schema validator.

The runners only guarantee Python 3 and PyYAML, so this implements the subset
of JSON Schema (2020-12 keywords) that the files in `schemas/` use:
type, enum, const, properties, required, additionalProperties, items,
minItems, uniqueItems, minLength, pattern, minimum, maximum, anyOf, $ref
(local "#/$defs/..." only). Unknown keywords are ignored, as the spec allows.
"""

import json
import re
from pathlib import Path
from typing import Any, Dict, List

SCHEMA_DIR = Path(__file__).resolve().parent.parent / "schemas"

_TYPES = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
}


def load_schema(name: str) -> Dict[str, Any]:
    with open(SCHEMA_DIR / f"{name}.schema.json", encoding="utf-8") as f:
        return json.load(f)


def validate(instance: Any, schema: Dict[str, Any]) -> List[str]:
    """Returns a list of "<path>: <problem>" strings; empty means valid."""
    errors: List[str] = []
    _validate(instance, schema, schema, "$", errors)
    return errors


def validate_named(instance: Any, name: str) -> List[str]:
    return validate(instance, load_schema(name))


def _resolve(root: Dict[str, Any], ref: str) -> Dict[str, Any]:
    if not ref.startswith("#/"):
        raise ValueError(f"only local $ref is supported: {ref}")
    node: Any = root
    for part in ref[2:].split("/"):
        node = node[part]
    return node


def _validate(inst, schema, root, path, errors):
    if "$ref" in schema:
        _validate(inst, _resolve(root, schema["$ref"]), root, path, errors)

    if "anyOf" in schema:
        if all(_collect(inst, s, root) for s in schema["anyOf"]):
            errors.append(f"{path}: does not match any allowed form")

    if "type" in schema:
        types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_TYPES[t](inst) for t in types):
            errors.append(
                f"{path}: expected {'/'.join(types)}, got {type(inst).__name__}"
            )
            return

    if "const" in schema and inst != schema["const"]:
        errors.append(f"{path}: must be {schema['const']!r}")
    if "enum" in schema and inst not in schema["enum"]:
        errors.append(f"{path}: {inst!r} is not one of {schema['enum']}")

    if isinstance(inst, str):
        if len(inst) < schema.get("minLength", 0):
            errors.append(f"{path}: shorter than {schema['minLength']}")
        if "pattern" in schema and not re.search(schema["pattern"], inst):
            errors.append(f"{path}: {inst!r} does not match {schema['pattern']}")

    if _TYPES["number"](inst):
        if "minimum" in schema and inst < schema["minimum"]:
            errors.append(f"{path}: below minimum {schema['minimum']}")
        if "maximum" in schema and inst > schema["maximum"]:
            errors.append(f"{path}: above maximum {schema['maximum']}")

    if isinstance(inst, list):
        if len(inst) < schema.get("minItems", 0):
            errors.append(f"{path}: needs at least {schema['minItems']} item(s)")
        if schema.get("uniqueItems"):
            seen = [json.dumps(i, sort_keys=True) for i in inst]
            if len(seen) != len(set(seen)):
                errors.append(f"{path}: items must be unique")
        if "items" in schema:
            for i, item in enumerate(inst):
                _validate(item, schema["items"], root, f"{path}[{i}]", errors)

    if isinstance(inst, dict):
        props = schema.get("properties", {})
        for key in schema.get("required", []):
            if key not in inst:
                errors.append(f"{path}: missing required property {key!r}")
        extra = schema.get("additionalProperties", True)
        for key, value in inst.items():
            if key in props:
                _validate(value, props[key], root, f"{path}.{key}", errors)
            elif extra is False:
                errors.append(f"{path}: unknown property {key!r}")
            elif isinstance(extra, dict):
                _validate(value, extra, root, f"{path}.{key}", errors)


def _collect(inst, schema, root) -> List[str]:
    errors: List[str] = []
    _validate(inst, schema, root, "$", errors)
    return errors
