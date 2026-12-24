from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest
import yaml
from mcp.extensions.skills.catalog import SkillCatalog

from praxis.compiler import compile_all
from praxis.models import WorkflowSpec, load_all_bundles

ROOT = Path(__file__).resolve().parent.parent


def test_all_workflow_specs_valid_and_schema_exported(tmp_path):
    bundles = load_all_bundles(ROOT / "workflows")
    assert set(bundles) == {"weekly-digest", "feedback-triage", "report-archive"}
    schema = WorkflowSpec.model_json_schema()
    # Validate serialized canonical specs against exported JSON Schema
    for b in bundles.values():
        raw = yaml.safe_load((b.root / "workflow.yaml").read_text(encoding="utf-8"))
        jsonschema.validate(raw, schema)
        assert b.digest().startswith("sha256:")
        assert len(b.evals) >= 4
    with pytest.raises(ValueError):
        bundles["weekly-digest"].spec.resolve_inputs({})  # missing required source_ref
    with pytest.raises(ValueError):
        bundles["weekly-digest"].spec.resolve_inputs({"source_ref": "batch_1", "evil": 1})


def test_compile_outputs_pass_official_schemas_and_skill_catalog(tmp_path):
    bundles = load_all_bundles(ROOT / "workflows")
    out = tmp_path / "build"
    manifest = compile_all(
        bundles,
        out_dir=out,
        seed_preferences_path=ROOT / "memory" / "preferences.json",
        mcp_url="http://127.0.0.1:8765/mcp",
    )
    assert manifest["file_count"] > 50
    plugin_schema = json.loads((ROOT / "workflows/schema/agent-plugin.schema.json").read_text())
    mcp_schema = json.loads((ROOT / "workflows/schema/agent-plugin-mcp.schema.json").read_text())
    plugin_json = json.loads((out / "plugins/agent-plugin/plugin.json").read_text())
    mcp_json = json.loads((out / "plugins/agent-plugin/mcp.json").read_text())
    jsonschema.validate(plugin_json, plugin_schema)
    jsonschema.validate(mcp_json, mcp_schema)

    # Official SkillCatalog parser validates frontmatter + computes sha256 manifests
    cat = SkillCatalog(out / "skills")
    assert len(cat.skills) == 3
    for uri, skill in cat.skills.items():
        assert skill.frontmatter["name"] in bundles
        assert "description" in skill.frontmatter

    # Check Codex/Claude/DSH native layouts emitted
    assert (out / "harnesses/codex-project/.agents/skills/weekly-digest/SKILL.md").exists()
    assert (out / "harnesses/claude-project/.claude/skills/report-archive/SKILL.md").exists()
    assert (out / "harnesses/dsh-project/.agents/skills/feedback-triage/SKILL.md").exists()
    assert (out / "plugins/claude-code/.claude-plugin/plugin.json").exists()


def test_thin_vs_standard_skill_body_differentiation(tmp_path):
    from praxis.spec import render_skill_markdown

    b = load_all_bundles(ROOT / "workflows")["weekly-digest"]
    std = render_skill_markdown(b, mode="standard", preference_snapshot=["Falcon-X 保密改写规则示例"])
    thin = render_skill_markdown(b, mode="thin")
    assert "Falcon-X 保密改写规则示例" in std
    assert "Falcon-X 保密改写规则示例" not in thin
    assert thin.startswith("---\nname: weekly-digest\n")
