"""Rendering canonical workflow bundles into Agent Skills SKILL.md documents."""

from __future__ import annotations

import json
from typing import Literal

from .models import WorkflowBundle


def skill_frontmatter(bundle: WorkflowBundle) -> dict[str, str]:
    return {"name": bundle.spec.id, "description": bundle.spec.description}


def render_skill_markdown(
    bundle: WorkflowBundle,
    *,
    mode: Literal["standard", "thin"] = "standard",
    preference_snapshot: list[str] | None = None,
    bridge_script: str | None = None,
    mcp_url: str | None = None,
) -> str:
    """Render a valid SKILL.md.

    mode="standard": embeds procedure and current preference snapshot (traditional skill).
    mode="thin": only routing and boundary guidance; pulls live preferences/steps via context call.
    """
    s = bundle.spec
    fm = f"---\nname: {s.id}\ndescription: {json.dumps(s.description, ensure_ascii=False)}\n---\n"
    lines: list[str] = [
        f"# {s.title}",
        "",
        "## 适用与不适用范围",
        f"适用示例：{'；'.join(s.triggers.positive[:3])}。",
        f"不适用示例（不要触发本工作流）：{'；'.join(s.triggers.negative[:2])}。",
        "",
    ]

    if bridge_script and mcp_url:
        bridge_note = (
            f"首选调用 MCP 工具（工具名 `praxis_context` / `praxis_step` / `praxis_verify` / "
            f"`praxis_feedback` / `praxis_search_workflows`，部分宿主带 `mcp__praxis__` 或服务器前缀）。"
            f"若当前会话没有这些 MCP 工具但可执行命令行，使用桥接脚本调用同一工作流服务：\n"
            f"`python3 \"{bridge_script}\" <tool_name> '<json_args>'`\n"
            f"桥接地址由环境变量 `PRAXIS_URL` 指定（默认 `{mcp_url.rstrip('/').replace('/mcp', '')}`）。"
        )
    else:
        bridge_note = (
            "通过宿主提供的 MCP 工具调用 `praxis_context`、`praxis_step`、`praxis_verify`"
            "（工具前缀可能是 `mcp__praxis__` 或宿主的服务器命名前缀）。"
        )
    lines += ["## 工具入口", bridge_note, ""]

    if mode == "thin":
        lines += [
            "## 工作流边界（Thin Skill 模式）",
            "本技能只负责路由。所有最新的个人偏好、历史纠正、步骤细节与验收规则都以服务端实时返回为准，不要凭记忆或旧文档臆测。",
            "",
            "1. 解析用户输入，必须调用 `praxis_context(workflow_id=\"" + s.id + "\", inputs={...})`；缺少必填输入时先追问用户。",
            "2. 严格按 `praxis_context` 返回的 `steps` 顺序执行：遇到 deterministic 步骤必须调用 `praxis_step(run_id, step_id)` 获取真实服务端结果；遇到 agentic 步骤按其 instruction 产出内容。",
            "3. 结合 context 返回的 `preferences`（个人偏好）与 `lessons`（历史纠正）产出内容，并遵守 `policy.hard_rules`。",
            "4. 必须调用 `praxis_verify(run_id, content=..., data=...)` 提交验收；若未通过按 checks 修正后重试，绝不把未经验证的草稿冒充已通过验收的结果。",
            "5. 任何需要 `approval` 或外部发送的高风险步骤，未经人工审批令牌严禁自行调用发送。",
        ]
    else:
        lines += [
            "## 输入要求",
        ]
        for name, field in s.inputs.items():
            req = "必填" if field.required else f"可选（默认 {field.default!r}）"
            lines.append(f"- `{name}`（{req}）：{field.description}")

        lines += ["", "## 执行步骤（必须按顺序遵循）"]
        for idx, st in enumerate(s.steps, 1):
            tag = "服务端步骤" if st.kind == "deterministic" else ("审批步骤" if st.kind == "approval" else "模型步骤")
            lines.append(f"{idx}. **[{st.id}｜{tag}] {st.title}**：{st.instruction}")

        lines += ["", "## 个人偏好基线（编译时快照）"]
        for rule in preference_snapshot or []:
            lines.append(f"- {rule}")

        lines += ["", "## 硬策略与红线（不可绕过）"]
        for rule in s.policy.hard_rules:
            lines.append(f"- {rule}")
        lines.append("- 提交入口固定为 `praxis_verify`，只有通过服务端 checks 才算完成。")

        assets = bundle.asset_files()
        if assets:
            lines += ["", "## 参考资料（按需阅读）"]
            for rel in sorted(assets):
                label = rel.split("/", 1)[1]
                lines.append(f"- `{rel}`：与本流程相关的边界与自检规则，起草前请阅读。")
            _ = label

    return fm + "\n" + "\n".join(lines).rstrip() + "\n"
