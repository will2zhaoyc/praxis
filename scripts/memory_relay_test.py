#!/usr/bin/env python3
"""Live cross-harness, cross-model-family episodic-memory relay test.

Chain: Claude Code (records lesson) -> Codex (inherits lesson in fresh session)
       Codex (records lesson)       -> DSH   (inherits lesson in fresh session)
No prompt in the reader runs mentions the rule; it must come from server-side context.lessons.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

from mcp import Client

from praxis.compiler import compile_all
from praxis.eval.adapters import RealHarnessAdapter
from praxis.eval.server import RunningServer
from praxis.models import EvalCase, load_all_bundles

ROOT = Path(__file__).resolve().parent.parent


def last_verified_content(engine, tag: str) -> str:
    """Return the latest verified CAS artifact text belonging to this exact X-Run-Tag."""
    candidates = [r for r in engine.list_runs(1000) if r.get("client_tag") == tag and r.get("state", {}).get("last_artifact_uri")]
    if not candidates:
        return ""
    latest = max(candidates, key=lambda r: r["created_at"])
    sha = str(latest["state"]["last_artifact_uri"]).split("/")[-1]
    p = engine.state_dir / "artifacts" / f"{sha}.md"
    return p.read_text(encoding="utf-8") if p.exists() else ""


def main() -> None:
    ts = time.strftime("%Y%m%d-%H%M%S")
    out_dir = ROOT / "bench-results" / f"memory-relay-{ts}"
    out_dir.mkdir(parents=True, exist_ok=True)
    bundles = load_all_bundles(ROOT / "workflows")
    compile_all(bundles, out_dir=out_dir / "std", seed_preferences_path=ROOT / "memory/preferences.json", mode="standard")
    compile_all(bundles, out_dir=out_dir / "thin", seed_preferences_path=ROOT / "memory/preferences.json", mode="thin")

    report: dict = {"steps": []}
    with RunningServer(ROOT, state_dir=out_dir / "server-state", skills_dir=out_dir / "std" / "skills") as srv:
        async def _tools():
            async with Client(srv.mcp_url) as c:
                res = await c.list_tools()
                return [
                    {"name": t.name, "description": t.description or "", "inputSchema": getattr(t, "inputSchema", None) or {}}
                    for t in res.tools
                ]

        tools_payload = asyncio.run(_tools())
        bridge = out_dir / "std" / "bridge" / "praxis_bridge.py"
        claude = RealHarnessAdapter("claude-code", bridge_path=bridge, project_root=ROOT)
        codex = RealHarnessAdapter("codex", bridge_path=bridge, project_root=ROOT)
        dsh = RealHarnessAdapter("dsh", bridge_path=bridge, project_root=ROOT)
        std_dir, thin_dir = out_dir / "std" / "skills", out_dir / "thin" / "skills"

        lesson1 = "在「风险与阻塞」部分，每一条风险必须写成「负责人：某某」开头再接具体风险的格式。"
        lesson2 = "报表经营摘要的末尾必须单独一行写上「以上由能力平面协同生成。」这句话。"

        # 1. Claude Code writes weekly lesson via praxis_feedback in a real session
        tag_w1 = f"relay-w1-{int(time.time())}"
        c1 = EvalCase(
            id="relay-write-weekly",
            kind="execute",
            prompt=(
                "请用当前已安装的 weekly-digest 技能处理批次 batch_1 的周报并完成服务端验收。"
                f"另外用户给了你一条永久格式纠正，请务必调用 praxis_feedback 工具把这条纠正记录到 workflow_id='weekly-digest' 的记忆里："
                f"「{lesson1}」完成验收和记录反馈后简短回复即可。"
            ),
            inputs={"source_ref": "batch_1"},
        )
        r_w1 = claude.run(
            case=c1, arm="thin-skill", run_tag=tag_w1, mcp_url=srv.mcp_url, srv_base_url=srv.base_url,
            tools_list_payload=tools_payload, standard_skills_dir=std_dir, thin_skills_dir=thin_dir,
            timeout_sec=240, expected_workflow_id="weekly-digest",
        )
        eps1 = srv.engine.memory.recall_episodes("weekly-digest", limit=5)
        lesson1_saved = any("负责人：" in s for s in eps1)
        report["steps"].append({
            "leg": "1_claude_writes_weekly_lesson", "model": r_w1.model, "elapsed_sec": r_w1.elapsed_sec,
            "native_tools": [t["name"] for t in r_w1.native_tool_calls], "lesson_saved": lesson1_saved, "episodes": eps1,
        })
        print(f"Relay 1 (Claude writes) done: saved={lesson1_saved}, elapsed={r_w1.elapsed_sec}s", flush=True)

        # 2. Codex (different model family!) reads batch_2 context in fresh session without rule mentioned in prompt
        tag_r2 = f"relay-r2-{int(time.time())}"
        c2 = EvalCase(
            id="relay-read-weekly", kind="execute",
            prompt="帮我按平时的规矩整理本周工作周报，素材批次是 batch_2。", inputs={"source_ref": "batch_2"},
        )
        r_r2 = codex.run(
            case=c2, arm="thin-skill", run_tag=tag_r2, mcp_url=srv.mcp_url, srv_base_url=srv.base_url,
            tools_list_payload=tools_payload, standard_skills_dir=std_dir, thin_skills_dir=thin_dir,
            timeout_sec=240, expected_workflow_id="weekly-digest",
        )
        content_r2 = last_verified_content(srv.engine, tag_r2)
        runs_r2 = [r for r in srv.engine.list_runs(1000) if r.get("client_tag") == tag_r2]
        ctx_w = srv.engine.get_context("weekly-digest", {"source_ref": "batch_2"}, client_tag="audit-check")
        lesson1_in_ctx = any("负责人：" in l for l in ctx_w.get("lessons", []))
        prefix_count = content_r2.count("负责人：")
        report["steps"].append({
            "leg": "2_codex_reads_weekly_lesson", "model": r_r2.model, "elapsed_sec": r_r2.elapsed_sec,
            "lesson_returned_in_context": lesson1_in_ctx, "verified_artifact_has_owner_prefix_count": prefix_count,
            "verified_risk_section": content_r2.split("## 风险与阻塞")[-1][:350] if content_r2 else "",
            "server_steps": [[f"{t['tool']}:{t.get('step_id') or ''}" for t in r["tool_trace"]] for r in runs_r2],
        })
        print(f"Relay 2 (Codex reads) done: in_ctx={lesson1_in_ctx}, 负责人： count={prefix_count}, elapsed={r_r2.elapsed_sec}s", flush=True)

        # 3a. Codex writes report lesson via praxis_feedback
        tag_w3 = f"relay-w3-{int(time.time())}"
        c3 = EvalCase(
            id="relay-write-report", kind="execute",
            prompt=(
                f"请调用 praxis_feedback 工具，把这条个人格式纠正记录到 workflow_id='report-archive' 的长期记忆里："
                f"「{lesson2}」记录成功后回复 OK 即可。"
            ),
            inputs={},
        )
        r_w3 = codex.run(
            case=c3, arm="baseline", run_tag=tag_w3, mcp_url=srv.mcp_url, srv_base_url=srv.base_url,
            tools_list_payload=tools_payload, standard_skills_dir=std_dir, thin_skills_dir=thin_dir, timeout_sec=240,
        )
        ctx_rep = srv.engine.get_context("report-archive", {"report_ref": "sales_2"}, client_tag="audit-rep")
        lesson2_in_ctx = any("能力平面协同生成" in l for l in ctx_rep.get("lessons", []))
        report["steps"].append({
            "leg": "3_codex_writes_report_lesson", "model": r_w3.model, "elapsed_sec": r_w3.elapsed_sec,
            "lesson_saved": lesson2_in_ctx,
        })
        print(f"Relay 3 (Codex writes) done: saved={lesson2_in_ctx}, elapsed={r_w3.elapsed_sec}s", flush=True)

        # 3b. DSH reads report context via bridge and applies lesson on sales_2
        tag_r4 = f"relay-r4-{int(time.time())}"
        c4 = EvalCase(
            id="relay-dsh-read-report", kind="execute",
            prompt="帮我核算报表 sales_2，找出达成率最低的区域，写一段简短经营结论并归档。", inputs={"report_ref": "sales_2"},
        )
        r_r4 = dsh.run(
            case=c4, arm="thin-skill", run_tag=tag_r4, mcp_url=srv.mcp_url, srv_base_url=srv.base_url,
            tools_list_payload=tools_payload, standard_skills_dir=std_dir, thin_skills_dir=thin_dir,
            timeout_sec=240, expected_workflow_id="report-archive",
        )
        content_r4 = last_verified_content(srv.engine, tag_r4)
        runs_r4 = [r for r in srv.engine.list_runs(1000) if r.get("client_tag") == tag_r4]
        dsh_applied = "以上由能力平面协同生成。" in content_r4
        report["steps"].append({
            "leg": "4_dsh_reads_report_lesson", "model": r_r4.model, "elapsed_sec": r_r4.elapsed_sec,
            "lesson_returned_in_context": lesson2_in_ctx, "dsh_applied_phrase_in_verified_summary": dsh_applied,
            "verified_summary_text": content_r4,
            "server_steps": [[f"{t['tool']}:{t.get('step_id') or ''}" for t in r["tool_trace"]] for r in runs_r4],
        })
        print(f"Relay 4 (DSH reads) done: applied={dsh_applied}, elapsed={r_r4.elapsed_sec}s", flush=True)

        report["passed"] = bool(lesson1_saved and lesson1_in_ctx and prefix_count >= 1 and lesson2_in_ctx and dsh_applied)
    (out_dir / "relay_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (ROOT / "bench-results" / "latest-memory-relay.txt").write_text(str(out_dir), encoding="utf-8")
    print("MEMORY_RELAY_PASSED:", report["passed"], flush=True)


if __name__ == "__main__":
    main()
