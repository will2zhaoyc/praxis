"""Canonical workflow specification models (versioned, harness-independent)."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator


RiskLevel = Literal["read", "internal_write", "external_send", "destructive"]
StepKind = Literal["deterministic", "agentic", "approval"]


class InputField(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["string", "integer", "number", "boolean", "object", "array"] = "string"
    description: str = ""
    required: bool = False
    default: Any = None

    def to_json_schema(self) -> dict[str, Any]:
        out: dict[str, Any] = {"type": self.type, "description": self.description}
        if self.default is not None:
            out["default"] = self.default
        return out


class TriggerSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    positive: list[str] = Field(default_factory=list)
    negative: list[str] = Field(default_factory=list)


class CapabilityBinding(BaseModel):
    """An abstract capability slot bound to a server-side adapter, not to a harness tool name."""

    model_config = ConfigDict(extra="forbid")
    slot: str
    risk: RiskLevel = "read"
    adapter: str
    description: str = ""


class StepSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-z][a-z0-9-]{0,40}$")
    kind: StepKind
    title: str
    instruction: str
    handler: str | None = None  # server deterministic handler, only for kind=deterministic
    required_before_verify: bool = False
    requires_approval: bool = False

    @property
    def needs_tool_call(self) -> bool:
        return self.kind in ("deterministic", "approval")


class PolicySpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hard_rules: list[str] = Field(default_factory=list)
    forbidden_patterns: list[str] = Field(default_factory=list)
    approval_actions: list[str] = Field(default_factory=list)
    risk_tier: Literal["low", "medium", "high"] = "low"


class VerifyCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    type: Literal[
        "contains_all",
        "not_regex",
        "regex_min_count",
        "max_chars",
        "min_chars",
        "no_local_paths",
        "required_steps",
    ]
    description: str = ""
    items: list[str] = Field(default_factory=list)
    pattern: str = ""
    min_count: int = 0
    value: int = 0


class VerifierSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    handler: str
    checks: list[VerifyCheck] = Field(default_factory=list)


class WorkflowSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: str = "1.0"
    id: str = Field(pattern=r"^[a-z][a-z0-9-]{0,62}$")
    version: str = Field(pattern=r"^\d+\.\d+\.\d+$")
    title: str
    description: str = Field(min_length=20, max_length=1024)
    inputs: dict[str, InputField] = Field(default_factory=dict)
    triggers: TriggerSpec = Field(default_factory=TriggerSpec)
    preference_refs: list[str] = Field(default_factory=list)
    capabilities: list[CapabilityBinding] = Field(default_factory=list)
    steps: list[StepSpec] = Field(default_factory=list)
    policy: PolicySpec = Field(default_factory=PolicySpec)
    verifier: VerifierSpec
    assets_dir: str = "assets"

    @field_validator("description")
    @classmethod
    def _no_newlines_in_description(cls, v: str) -> str:
        return re.sub(r"\s+", " ", v).strip()

    def validate_invariants(self) -> None:
        step_ids = [s.id for s in self.steps]
        if len(step_ids) != len(set(step_ids)):
            raise ValueError(f"duplicate step ids in {self.id}: {step_ids}")
        for s in self.steps:
            if s.kind == "deterministic" and not s.handler:
                raise ValueError(f"deterministic step {s.id} requires a handler")
        slot_names = [c.slot for c in self.capabilities]
        if len(slot_names) != len(set(slot_names)):
            raise ValueError(f"duplicate capability slots in {self.id}")

    def input_json_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {k: f.to_json_schema() for k, f in self.inputs.items()},
            "required": [k for k, f in self.inputs.items() if f.required],
            "additionalProperties": False,
        }

    def resolve_inputs(self, raw: dict[str, Any] | None) -> dict[str, Any]:
        raw = dict(raw or {})
        unknown = set(raw) - set(self.inputs)
        if unknown:
            raise ValueError(f"unknown input keys for {self.id}: {sorted(unknown)}")
        out: dict[str, Any] = {}
        missing: list[str] = []
        for name, field in self.inputs.items():
            val = raw.get(name, field.default)
            if val is None:
                if field.required:
                    missing.append(name)
            else:
                expected = {
                    "string": str,
                    "integer": int,
                    "number": (int, float),
                    "boolean": bool,
                    "object": dict,
                    "array": list,
                }[field.type]
                if not isinstance(val, expected) or (field.type in ("integer", "number") and isinstance(val, bool)):
                    raise ValueError(f"input {name} expects {field.type}, got {type(val).__name__}")
                out[name] = val
        if missing:
            raise ValueError(f"missing required inputs for {self.id}: {missing}")
        return out


class EvalCase(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    kind: Literal["execute", "trigger_probe"] = "execute"
    prompt: str
    inputs: dict[str, Any] = Field(default_factory=dict)
    should_trigger: bool = True
    tags: list[str] = Field(default_factory=list)
    notes: str = ""


class WorkflowBundle:
    def __init__(self, spec: WorkflowSpec, root: Path, evals: list[EvalCase]):
        self.spec = spec
        self.root = root
        self.evals = evals

    @property
    def assets_path(self) -> Path:
        return self.root / self.spec.assets_dir

    def asset_files(self) -> dict[str, bytes]:
        base = self.assets_path
        if not base.is_dir():
            return {}
        out: dict[str, bytes] = {}
        for p in sorted(base.rglob("*")):
            if p.is_file() and not p.name.startswith(".") and "__pycache__" not in p.parts:
                rel = Path("assets") / p.relative_to(base)
                out[rel.as_posix()] = p.read_bytes()
        return out

    def digest(self) -> str:
        payload = {
            "spec": self.spec.model_dump(mode="json"),
            "assets": {k: hashlib.sha256(v).hexdigest() for k, v in self.asset_files().items()},
        }
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        return "sha256:" + hashlib.sha256(raw).hexdigest()


def load_workflow_bundle(directory: str | Path) -> WorkflowBundle:
    directory = Path(directory)
    raw = yaml.safe_load((directory / "workflow.yaml").read_text(encoding="utf-8"))
    spec = WorkflowSpec.model_validate(raw)
    spec.validate_invariants()
    evals_file = directory / "evals.yaml"
    evals: list[EvalCase] = []
    if evals_file.exists():
        raw_cases = yaml.safe_load(evals_file.read_text(encoding="utf-8")) or []
        evals = [EvalCase.model_validate(c) for c in raw_cases]
    return WorkflowBundle(spec=spec, root=directory, evals=evals)


def load_all_bundles(workflows_dir: str | Path) -> dict[str, WorkflowBundle]:
    workflows_dir = Path(workflows_dir)
    bundles: dict[str, WorkflowBundle] = {}
    for child in sorted(workflows_dir.iterdir()):
        if child.is_dir() and (child / "workflow.yaml").exists():
            bundle = load_workflow_bundle(child)
            if bundle.spec.id in bundles:
                raise ValueError(f"duplicate workflow id {bundle.spec.id}")
            bundles[bundle.spec.id] = bundle
    if not bundles:
        raise ValueError(f"no workflows found in {workflows_dir}")
    return bundles
