from __future__ import annotations

import json
import pathlib
import subprocess
from collections.abc import Mapping
from typing import Any

from jsonschema import Draft7Validator

RECORDED_CODEX_CLI_VERSION = "0.177.4"

INITIALIZE_PARAMS_SCHEMA: dict[str, Any] = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "title": "InitializeParams",
    "type": "object",
    "required": ["clientInfo"],
    "properties": {
        "clientInfo": {"$ref": "#/definitions/ClientInfo"},
        "capabilities": {
            "anyOf": [
                {"$ref": "#/definitions/InitializeCapabilities"},
                {"type": "null"},
            ]
        },
    },
    "definitions": {
        "ClientInfo": {
            "type": "object",
            "required": ["name", "version"],
            "properties": {
                "name": {"type": "string"},
                "title": {"type": ["string", "null"]},
                "version": {"type": "string"},
            },
        },
        "InitializeCapabilities": {
            "type": "object",
            "properties": {
                "experimentalApi": {"type": "boolean", "default": False},
                "explicitGatewayOauth": {"type": "boolean"},
                "extensions": {"type": ["object", "null"], "additionalProperties": True},
                "mcpServerOpenaiFormElicitation": {"type": "boolean"},
                "optOutNotificationMethods": {
                    "type": ["array", "null"],
                    "items": {"type": "string"},
                },
                "requestAttestation": {"type": "boolean", "default": False},
                "requiredHumanApproval": {"type": "boolean"},
            },
        },
    },
}


def validate_initialize_params(
    params: Mapping[str, Any],
    schema: Mapping[str, Any] | None = None,
) -> list[str]:
    validator = Draft7Validator(dict(schema if schema is not None else INITIALIZE_PARAMS_SCHEMA))
    return [error.message for error in sorted(validator.iter_errors(dict(params)), key=lambda err: list(err.path))]


def generate_live_codex_initialize_schema(codex_bin: str, out_dir: pathlib.Path) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [codex_bin, "app-server", "generate-json-schema", "--out", str(out_dir)],
        check=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    schema_path = out_dir / "v1" / "InitializeParams.json"
    return json.loads(schema_path.read_text(encoding="utf-8"))
