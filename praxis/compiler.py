"""Cross-harness compiler: Canonical WorkflowSpec -> skills, plugins, rules and MCP configs."""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

from .memory import MemoryStore
from .models import WorkflowBundle, WorkflowSpec
from .spec import render_skill_markdown


AGENT_PLUGIN_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
AGENT_PLUGIN_MCP_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"


def _write(path: Path, content: str | bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")


def _sha256_file(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


def build_bridge_script(out_path: Path) -> str:
    import praxis.bridge as bridge_mod

    text = Path(bridge_mod.__file__).read_text(encoding="utf-8")
    _write(out_path, text)
    out_path.chmod(0o755)
    return str(out_path.resolve())


def _populate_skill_dir(
    dest: Path,
    bundle: WorkflowBundle,
    *,
    mode: str,
    pref_rules: list[str],
    bridge_abs_path: str,
    mcp_url: str,
    include_bridge_file: bool = True,
    include_spec_copy: bool = True,
) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    body = render_skill_markdown(
        bundle,
        mode=mode,  # type: ignore[arg-type]
        preference_snapshot=pref_rules,
        bridge_script=bridge_abs_path,
        mcp_url=mcp_url,
    )
    _write(dest / "SKILL.md", body)
    for rel, raw in bundle.asset_files().items():
        _write(dest / rel, raw)
    if include_spec_copy:
        _write(dest / "references" / "workflow.yaml", (bundle.root / "workflow.yaml").read_text(encoding="utf-8"))
    if include_bridge_file:
        _write(dest / "scripts" / "praxis_bridge.py", Path(bridge_abs_path).read_bytes())
        (dest / "scripts" / "praxis_bridge.py").chmod(0o755)


def compile_all(
    bundles: dict[str, WorkflowBundle],
    *,
    out_dir: str | Path,
    seed_preferences_path: str | Path,
    mcp_url: str = "http://127.0.0.1:8765/mcp",
    mode: str = "standard",
) -> dict[str, Any]:
    out_dir = Path(out_dir)
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)

    # Build a temporary preference resolver to embed compile-time snapshots for standard skills.
    mem = MemoryStore(out_dir / ".compiler-state", seed_preferences_path)
    pref_map = {wid: [p["rule"] for p in mem.get_preferences(b.spec.preference_refs)] for wid, b in bundles.items()}
    shutil.rmtree(out_dir / ".compiler-state", ignore_errors=True)

    bridge_path = build_bridge_script(out_dir / "bridge" / "praxis_bridge.py")

    # 1. Canonical skill directory (used by Skills over MCP and official Skills clients)
    canonical_skills_dir = out_dir / "skills"
    for b in bundles.values():
        pref_rules = pref_map[b.spec.id]
        _populate_skill_dir(
            canonical_skills_dir / b.spec.id,
            b,
            mode=mode,
            pref_rules=pref_rules,
            bridge_abs_path=bridge_path,
            mcp_url=mcp_url,
        )

    # 2. Official Agent Plugins 1.0.0 package
    ap_dir = out_dir / "plugins" / "agent-plugin"
    plugin_json = {
        "$schema": AGENT_PLUGIN_SCHEMA,
        "name": "praxis-workflows",
        "version": "0.1.0",
        "description": "Cross-harness personal workflows backed by the praxis MCP capability and policy service.",
        "license": "MIT",
        "keywords": ["workflows", "procedural-memory", "mcp"],
        "extensions": {
            "com.praxis": {
                "mode": mode,
                "mcpServerName": "praxis",
            }
        },
    }
    _write(ap_dir / "plugin.json", json.dumps(plugin_json, ensure_ascii=False, indent=2))
    mcp_json = {
        "$schema": AGENT_PLUGIN_MCP_SCHEMA,
        "mcpServers": {
            "praxis": {
                "type": "streamable-http",
                "url": mcp_url,
            }
        },
    }
    _write(ap_dir / "mcp.json", json.dumps(mcp_json, ensure_ascii=False, indent=2))
    for b in bundles.values():
        _populate_skill_dir(
            ap_dir / "skills" / b.spec.id,
            b,
            mode=mode,
            pref_rules=pref_map[b.spec.id],
            bridge_abs_path=bridge_path,
            mcp_url=mcp_url,
        )

    # 3. Claude Code native plugin + project-level native skills
    cc_plugin = out_dir / "plugins" / "claude-code"
    _write(
        cc_plugin / ".claude-plugin" / "plugin.json",
        json.dumps(
            {
                "name": "praxis-workflows",
                "version": "0.1.0",
                "description": plugin_json["description"],
            },
            ensure_ascii=False,
            indent=2,
        ),
    )
    _write(
        cc_plugin / ".mcp.json",
        json.dumps({"mcpServers": {"praxis": {"type": "http", "url": mcp_url}}}, indent=2),
    )
    for b in bundles.values():
        _populate_skill_dir(
            cc_plugin / "skills" / b.spec.id,
            b,
            mode=mode,
            pref_rules=pref_map[b.spec.id],
            bridge_abs_path=bridge_path,
            mcp_url=mcp_url,
        )

    cc_proj = out_dir / "harnesses" / "claude-project"
    _write(cc_proj / ".mcp.json", (cc_plugin / ".mcp.json").read_text(encoding="utf-8"))
    for b in bundles.values():
        _populate_skill_dir(
            cc_proj / ".claude" / "skills" / b.spec.id,
            b,
            mode=mode,
            pref_rules=pref_map[b.spec.id],
            bridge_abs_path=bridge_path,
            mcp_url=mcp_url,
        )

    # 4. Codex project skills (.agents/skills) + native plugin manifest + AGENTS.md bootstrap
    codex_proj = out_dir / "harnesses" / "codex-project"
    _write(
        codex_proj / ".mcp.json",
        json.dumps({"mcpServers": {"praxis": {"type": "http", "url": mcp_url}}}, indent=2),
    )
    _write(
        codex_proj / ".codex-plugin" / "plugin.json",
        json.dumps(
            {
                "name": "praxis-workflows",
                "version": "0.1.0",
                "description": plugin_json["description"],
                "skills": "./skills/",
                "mcpServers": "./.mcp.json",
                "interface": {
                    "displayName": "Workflow Plane",
                    "shortDescription": "Shared personal workflows with server-side policy and verification",
                    "defaultPrompt": "用个人工作流处理这个任务",
                },
            },
            ensure_ascii=False,
            indent=2,
        ),
    )
    for b in bundles.values():
        for base in (codex_proj / ".agents" / "skills" / b.spec.id, codex_proj / "skills" / b.spec.id):
            _populate_skill_dir(
                base,
                b,
                mode=mode,
                pref_rules=pref_map[b.spec.id],
                bridge_abs_path=bridge_path,
                mcp_url=mcp_url,
            )
    _write(
        codex_proj / "AGENTS.md",
        "# 工作流项目约定\n\n"
        "本工作区包含个人标准工作流技能（`.agents/skills/`）。处理周报、用户反馈去重与回复审批、经营报表核算归档等任务时，"
        "优先匹配并阅读对应 `SKILL.md`，并优先通过已配置的 `praxis` MCP 工具执行上下文获取、确定性步骤与最终验收。\n",
    )

    # 5. Cursor project (.cursor/skills + rule + mcp config)
    cursor_proj = out_dir / "harnesses" / "cursor-project"
    _write(cursor_proj / ".cursor" / "mcp.json", (cc_proj / ".mcp.json").read_text(encoding="utf-8"))
    _write(
        cursor_proj / ".cursor" / "rules" / "praxis.mdc",
        "---\ndescription: 个人工作流入口约定\nalwaysApply: false\n---\n\n"
        "当用户请求匹配 `.cursor/skills/` 下的工作流时，先阅读对应 `SKILL.md` 并使用 `praxis` MCP 工具执行。\n",
    )
    for b in bundles.values():
        _populate_skill_dir(
            cursor_proj / ".cursor" / "skills" / b.spec.id,
            b,
            mode=mode,
            pref_rules=pref_map[b.spec.id],
            bridge_abs_path=bridge_path,
            mcp_url=mcp_url,
        )

    # 6. DeepSeek Harness project (.agents/skills native project-agents rank 200 discovery)
    dsh_proj = out_dir / "harnesses" / "dsh-project"
    for b in bundles.values():
        _populate_skill_dir(
            dsh_proj / ".agents" / "skills" / b.spec.id,
            b,
            mode=mode,
            pref_rules=pref_map[b.spec.id],
            bridge_abs_path=bridge_path,
            mcp_url=mcp_url,
        )

    # JSON Schema for workflow.yaml
    workflow_schema = WorkflowSpec.model_json_schema()
    workflow_schema["$id"] = "https://praxis.local/schemas/workflow-1.0.json"
    _write(out_dir / "schema" / "workflow.schema.json", json.dumps(workflow_schema, ensure_ascii=False, indent=2))
    _write(
        bundles[next(iter(bundles))].root.parent / "schema" / "workflow.schema.json",
        json.dumps(workflow_schema, ensure_ascii=False, indent=2),
    )

    # Manifest: every emitted file hash + workflow digest provenance
    files_manifest = []
    for p in sorted(out_dir.rglob("*")):
        if p.is_file() and p.name != "manifest.json":
            files_manifest.append({"path": p.relative_to(out_dir).as_posix(), "sha256": _sha256_file(p)})
    manifest = {
        "compiler": "praxis/0.1.0",
        "mode": mode,
        "mcp_url": mcp_url,
        "workflows": {wid: {"version": b.spec.version, "digest": b.digest()} for wid, b in bundles.items()},
        "package_root": "plugins/agent-plugin",
        "claude_plugin_root": "plugins/claude-code",
        "harness_templates": {
            "claude-code": "harnesses/claude-project",
            "codex": "harnesses/codex-project",
            "cursor": "harnesses/cursor-project",
            "dsh": "harnesses/dsh-project",
        },
        "files": files_manifest,
        "file_count": len(files_manifest),
    }
    _write(out_dir / "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
    return manifest
