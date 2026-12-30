"""The model's inputs for each security tool.

The models carry no docstrings: the SDK would publish one as the description of the input object.
An optional input uses ``default_factory`` because the schema then says nothing about a default; the
tools forward only what the model sent, so that value is never used.
"""
from __future__ import annotations

import json
from typing import Annotated, Any, Literal

from hermes_sdk import ToolParams
from pydantic import BeforeValidator, Field, WithJsonSchema


# Models sometimes send an object or a boolean as a string, or one object where a list belongs. Hermes
# repairs that for tools with a plain JSON schema but not for these typed inputs, so it happens here.
def _object(value):
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (ValueError, RecursionError):
            return value
        return parsed if isinstance(parsed, dict) else value
    return value


def _objects(value):
    return [value] if isinstance(value, dict) else value


def _boolean(value):
    return {"true": True, "false": False}.get(value.strip().lower(), value) if isinstance(value, str) else value


Object = Annotated[dict[str, Any], BeforeValidator(_object), WithJsonSchema({"type": "object"})]
Objects = Annotated[list[Object], BeforeValidator(_objects)]
Flag = Annotated[bool, BeforeValidator(_boolean)]
ScanId = Annotated[str, Field(description="Existing scan ID returned by start.", min_length=1)]


class StartParams(ToolParams):
    path: str = Field(description="Repository folder to scan; never the home or filesystem root.", min_length=1)
    mode: Literal["standard", "deep", "diff"] = Field("standard", description="standard = full codebase, diff = recent changes, deep = more thorough full scan.")
    allow_tests: Flag = Field(False, description="Set true only if the user asked to run tests/repros to confirm findings.")
    context: str = Field(default_factory=str, description="Optional extra context from the user (what the app does, areas to focus on).", max_length=8000)
    scope: list[str] = Field(default_factory=list, description="Optional: limit the scan to these folders or globs.")
    base: str = Field(default_factory=str, description="Advanced: diff base revision (default is automatic).")
    head: str = Field(default_factory=str, description="Advanced: diff head revision.")
    safety_level: Literal["static", "local-safe", "active-authorized"] = Field(default_factory=lambda: "static", description="Advanced; prefer allow_tests.")
    dependency_check: Flag = Field(True, description="Advanced: false skips the dependency check, only if the user does not want package names and versions sent to OSV.")
    planner: Literal[3, 4] = Field(4, description="Advanced, standard mode: 4, the default, adds cross-file questions from an import map of the code; 3 plans by folder only.")


class GetParams(ToolParams):
    scan_id: ScanId
    section: str = Field(default_factory=str, description="Section to read: next (the one step to do now: dispatch, wait, validate, chains, finalize, done or blocked, with its items; read it first on every turn of a scan), summary (scan header: digest, methodology, submit instructions, packet IDs), packets, inventory, candidates, coverage, workers, validations, chains, activity, findings, manifest, or report. Use summary then packets when a start or get result is truncated.")
    limit: int = Field(50, description="Maximum records per page; reduce if the response is truncated.", ge=1, le=500)
    offset: int = Field(0, description="Zero-based page offset.", ge=0)


class CheckpointParams(ToolParams):
    scan_id: ScanId
    coverage: Objects = Field(description="Coverage units with unit, state, and note. Optional deployment:<inventory path>#<key> units carry structured deployment detail; parent checkpoints resolve or defer pending evidence (see worker-packet.md).")
    note: str = Field(default_factory=str, description="Progress note without literal secrets.", max_length=4000)
    blocked: Flag = Field(False, description="True when the scan cannot go on (for example a plugin error after one retry); the note becomes the plain reason the workbench shows.")


class SubmitWorkerResultParams(ToolParams):
    payload: Object = Field(description="Canonical worker result with scanId, attemptId, workerRole, snapshotDigest, methodologyVersion, candidates and coverage.")


class RecordValidationsParams(ToolParams):
    scan_id: ScanId
    receipts: Objects = Field(default_factory=list, description="Validation receipts to record; the service checks their evidence.")
    plans: Objects = Field(default_factory=list, description="Validation plans subject to the existing scan policy and grants.")


class RecordChainsParams(ToolParams):
    scan_id: ScanId
    explanations: Object = Field(default_factory=dict, description="Optional title and summary explanations keyed by existing chain ID.")


class ScanParams(ToolParams):
    scan_id: ScanId


class ExportParams(ToolParams):
    scan_id: ScanId
    fmt: Literal["md", "sarif", "json", "csv"] = Field(description="Export format.")
