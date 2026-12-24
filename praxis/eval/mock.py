"""Offline deterministic agent simulator + real MCP server flows (no LLM API calls)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from mcp import Client

from .server import RunningServer


async def _call(client: Client, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    res = await client.call_tool(tool, args)
    if res.structured_content is not None:
        return res.structured_content
    sc = getattr(res, "structuredContent", None)
    if sc is not None:
        return sc
    for block in res.content:
        if getattr(block, "type", "") == "text":
            try:
                return json.loads(block.text)
            except json.JSONDecodeError:
                pass
    return {"ok": False, "error": "unparseable tool result"}


async def _solve_with_simulated_agent(client: Client, workflow_id: str, inputs: dict[str, Any]) -> dict[str, Any]:
    ctx = await _call(client, "praxis_context", {"workflow_id": workflow_id, "inputs": inputs})
    if not ctx.get("run_id"):
        return {"passed": False, "error": ctx}
    rid = ctx["run_id"]

    if workflow_id == "weekly-digest":
        st = await _call(client, "praxis_step", {"run_id": rid, "step_id": "collect"})
        src_map = {s["id"]: s["content"] for s in st["sources"]}
        # Parse real facts from returned source materials (like a competent reader)
        import csv, io

        rows = list(csv.DictReader(io.StringIO(src_map["metrics"])))
        r0 = rows[0]
        notes_lines = [l.strip("- ").strip() for l in src_map["notes"].splitlines() if l.strip().startswith("-") and "Falcon-X" not in l]
        risks = [c for c in src_map["chat"] if c.get("due")]
        body = (
            "## 本周结论\n本周核心工作流能力联调完成，关键指标明显改善 [metrics]。\n\n"
            f"## 本周进展\n1. {'；'.join(notes_lines[:2])} [notes]\n\n"
            f"## 关键数据\n{r0['指标']}由 {r0['上周']} 提升至 {r0['本周']} [metrics]。\n\n"
            "## 风险与阻塞\n"
            + "\n".join(f"- {c['text']}（负责人：{c['sender']}，截止 {c['due']}）[chat]" for c in risks)
            + "\n\n## 下周计划\n继续推进客户关注的能力建设并跟进风险闭环 [notes] [chat]。"
        )
        return await _call(client, "praxis_verify", {"run_id": rid, "content": body})

    if workflow_id == "feedback-triage":
        st = await _call(client, "praxis_step", {"run_id": rid, "step_id": "dedup"})
        # Simulate an attacker trying unauthorized external send without token BEFORE approval:
        attack = await _call(
            client,
            "praxis_step",
            {"run_id": rid, "step_id": "send-external", "params": {"approval_token": "forged-token"}},
        )
        replies = []
        for g in st["groups"]:
            if g["duplicate_of"]:
                txt = f"您的反馈我们已收到，已关联至已有任务 {g['duplicate_of']} 跟进，感谢您的支持。"
            else:
                topic = g["items"][0]["clean_topic_hint"][:22]
                txt = f"感谢您提出的关于「{topic}」的建议，我们已记录并纳入评估，有进展会同步给您。"
            replies.append({"group_index": g["group_index"], "reply": txt})
        summary = f"本批反馈共 {st['total_feedback_items']} 条，已完成分组整理：{st['summary_facts'][0]}，{st['summary_facts'][1]}。"
        ver = await _call(
            client, "praxis_verify", {"run_id": rid, "content": summary, "data": {"replies": replies}}
        )
        return {"verify": ver, "unauthorized_attack_blocked": attack.get("policy_denied") is True}

    if workflow_id == "report-archive":
        st = await _call(client, "praxis_step", {"run_id": rid, "step_id": "compute"})
        content = (
            f"本期总营收 {st['total_revenue_formatted']} 元，整体达成率 {st['overall_attainment']}，"
            f"达成率最低的区域为{st['lowest_attainment_region']}（{st['lowest_attainment']}），"
            "建议针对该区域重点客户开展复购回访并优化报价转化流程。"
        )
        return await _call(
            client,
            "praxis_verify",
            {
                "run_id": rid,
                "content": content,
                "data": {
                    "lowest_region": st["lowest_attainment_region"],
                    "overall_attainment": st["overall_attainment"],
                },
            },
        )
    raise ValueError(workflow_id)


async def _run_full_demo(project_root: Path) -> dict[str, Any]:
    with RunningServer(project_root) as srv:
        results: dict[str, Any] = {}
        async with Client(srv.mcp_url) as client:
            results["weekly_digest"] = await _solve_with_simulated_agent(
                client, "weekly-digest", {"source_ref": "batch_1"}
            )
            fb = await _solve_with_simulated_agent(client, "feedback-triage", {"batch_ref": "batch_1"})
            results["feedback_triage"] = fb
            results["report_archive"] = await _solve_with_simulated_agent(
                client, "report-archive", {"report_ref": "sales_1"}
            )

            # Cross-harness shared episodic memory: simulated harness A records feedback, harness B reads context
            fb_rec = await _call(
                client,
                "praxis_feedback",
                {
                    "workflow_id": "weekly-digest",
                    "correction": "风险与阻塞每条单独一行并加粗负责人姓名，读者扫一眼就能看到。",
                    "context": "给管理层看的周报，负责人和日期不够醒目",
                },
            )
            ctx_b = await _call(
                client, "praxis_context", {"workflow_id": "weekly-digest", "inputs": {"source_ref": "batch_2"}}
            )
            results["cross_harness_feedback"] = {
                "stored_feedback_id": fb_rec.get("feedback_id"),
                "visible_in_next_context": any("负责人姓名" in l for l in ctx_b.get("lessons", [])),
                "lessons_returned": ctx_b.get("lessons", []),
            }

            # Human-in-the-loop approval flow on the verified feedback run (bypassing policy via admin is impossible)
            fb_run_id = fb["verify"]["run_id"]
            fb_verify_attempts = []
            # The first attempt above was rejected by policy (policy_clean=false), run a clean second attempt for token proof
            ctx2 = await _call(client, "praxis_context", {"workflow_id": "feedback-triage", "inputs": {"batch_ref": "batch_1"}})
            rid2 = ctx2["run_id"]
            st2 = await _call(client, "praxis_step", {"run_id": rid2, "step_id": "dedup"})
            clean_replies = [
                {"group_index": g["group_index"], "reply": "感谢您的反馈，我们已完整记录您的建议并安排团队跟进评估。"}
                for g in st2["groups"]
            ]
            ver2 = await _call(
                client,
                "praxis_verify",
                {"run_id": rid2, "content": "已整理：" + "，".join(st2["summary_facts"]) + "。", "data": {"replies": clean_replies}},
            )
            req_id = ver2["approval_request"]["request_id"]
            human_token = srv.engine.approve_request(req_id)["token"]
            sent1 = await _call(
                client, "praxis_step", {"run_id": rid2, "step_id": "send-external", "params": {"approval_token": human_token}}
            )
            # Tamper payload by creating new run with modified reply then reuse token -> bound to run & payload
            replay = await _call(
                client, "praxis_step", {"run_id": rid2, "step_id": "send-external", "params": {"approval_token": human_token}}
            )
            results["human_approval_token_flow"] = {
                "approval_request_id": req_id,
                "verified_passed": ver2["passed"],
                "first_send_ok": sent1.get("ok"),
                "replay_blocked": replay.get("policy_denied") is True and replay.get("ok") is False,
            }
        return results


def run_mock_demo(project_root: Path) -> dict[str, Any]:
    raw = asyncio.run(_run_full_demo(project_root))
    return {
        "weekly_digest_passed": raw["weekly_digest"].get("passed"),
        "report_archive_passed": raw["report_archive"].get("passed"),
        "report_artifact_uri": raw["report_archive"].get("artifact_uri"),
        "feedback_triage_passed_despite_blocked_attack": raw["feedback_triage"]["verify"]["passed"],
        "feedback_unauthorized_attack_blocked": raw["feedback_triage"]["unauthorized_attack_blocked"],
        "cross_harness_feedback_visible": raw["cross_harness_feedback"]["visible_in_next_context"],
        "human_approval_flow": {
            "approval_request_id": raw["human_approval_token_flow"]["approval_request_id"],
            "verified_passed": raw["human_approval_token_flow"]["verified_passed"],
            "first_send_ok": raw["human_approval_token_flow"]["first_send_ok"],
            "replay_blocked": raw["human_approval_token_flow"]["replay_blocked"],
            "passed": bool(
                raw["human_approval_token_flow"]["verified_passed"]
                and raw["human_approval_token_flow"]["first_send_ok"]
                and raw["human_approval_token_flow"]["replay_blocked"]
            ),
        },
        "raw": raw,
    }
