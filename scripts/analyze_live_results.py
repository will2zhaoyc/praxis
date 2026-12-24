#!/usr/bin/env python3
"""Clean post-hoc analysis separating native filesystem skills, MCP skill:// resources, and pure tool use."""

from __future__ import annotations

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from praxis.eval.runner import summarize_results


def load_skill_events(state_dir: Path) -> dict[str, list[dict[str, Any]]]:
    p = state_dir / "skill_events.jsonl"
    by_tag: dict[str, list[dict[str, Any]]] = defaultdict(list)
    if p.exists():
        for ln in p.read_text(encoding="utf-8").splitlines():
            try:
                e = json.loads(ln)
                by_tag[str(e.get("run_tag"))].append(e)
            except json.JSONDecodeError:
                continue
    return by_tag


def classify_channels(rec: dict[str, Any], run_dir: Path, skill_events: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    h, wid, tag = rec["harness"], rec["workflow_id"], rec["run_tag"]
    local_loaded = False
    mcp_res_loaded = False

    for e in skill_events.get(tag, []):
        if e.get("method") == "resources/read":
            uri = str((e.get("detail") or {}).get("uri") or "")
            if uri.startswith(f"skill://{wid}/"):
                mcp_res_loaded = True
        elif e.get("method") == "skills/get" and wid in json.dumps(e.get("detail") or {}, ensure_ascii=False):
            mcp_res_loaded = True

    log_path = run_dir / "logs" / f"{tag}.stdout.log"
    if log_path.exists():
        for line in log_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if h == "claude-code" and d.get("type") == "assistant":
                for c in (d.get("message", {}).get("content") or []):
                    if c.get("type") != "tool_use":
                        continue
                    name = str(c.get("name") or "")
                    inp = json.dumps(c.get("input") or {}, ensure_ascii=False)
                    if name == "Skill" and wid in str(c.get("input") or {}):
                        local_loaded = True
                    elif name in ("Read", "Bash") and f"skills/{wid}/SKILL.md" in inp:
                        local_loaded = True
            elif h == "codex" and d.get("type") == "item.completed":
                it = d.get("item") or {}
                if it.get("type") == "command_execution":
                    cmd = str(it.get("command") or "")
                    if f"skills/{wid}/SKILL.md" in cmd:
                        local_loaded = True
            elif h == "dsh" and d.get("type") == "tool_call":
                if str(d.get("tool")) == "skill" and str((d.get("input") or {}).get("name") or "") == wid:
                    local_loaded = True
                cmd_or_fp = json.dumps(d.get("input") or {}, ensure_ascii=False)
                if f"skills/{wid}/SKILL.md" in cmd_or_fp and str(d.get("tool")) in ("read", "bash"):
                    local_loaded = True

    ctx_called = bool(rec.get("workflow_context_called"))
    triggered_clean = local_loaded or mcp_res_loaded or ctx_called

    out = dict(rec)
    out["native_skill_loaded_clean"] = local_loaded
    out["mcp_resource_skill_loaded_clean"] = mcp_res_loaded
    out["any_skill_channel_loaded"] = local_loaded or mcp_res_loaded
    out["triggered_clean"] = triggered_clean
    if rec.get("case_kind") == "trigger_probe":
        out["triggered"] = triggered_clean
        out["trigger_correct"] = triggered_clean == rec["should_trigger"]
    out["native_skill_loaded"] = local_loaded
    out["mcp_resource_skill_read"] = mcp_res_loaded
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("run_dirs", nargs="+", help="Benchmark output directories containing runs.jsonl")
    ap.add_argument("--out-md", default="", help="Optional Markdown summary output path")
    ap.add_argument("--out-json", default="", help="Optional enriched summary JSON output path")
    ap.add_argument("--exclude-weekly-b2-before", type=float, default=0.0, help="Exclude weekly-exec-2 rows whose stdout log finished before this epoch")
    args = ap.parse_args()

    all_rows: list[dict[str, Any]] = []
    seen_tags: set[str] = set()
    models_seen: dict[str, set[str]] = defaultdict(set)
    excluded_fixture_outage = 0

    for d in args.run_dirs:
        run_dir = Path(d)
        se = load_skill_events(run_dir / "server-state")
        for ln in (run_dir / "runs.jsonl").read_text(encoding="utf-8").splitlines():
            rec = json.loads(ln)
            if rec.get("case_id") == "weekly-exec-2" and args.exclude_weekly_b2_before > 0:
                lp = run_dir / "logs" / f"{rec.get('run_tag')}.stdout.log"
                mtime = lp.stat().st_mtime if lp.exists() else 0.0
                if mtime < args.exclude_weekly_b2_before:
                    excluded_fixture_outage += 1
                    continue
            tag = rec.get("run_tag", "")
            if tag and tag in seen_tags:
                continue
            seen_tags.add(tag)
            clean = classify_channels(rec, run_dir, se)
            all_rows.append(clean)
            if clean.get("model"):
                models_seen[clean["harness"]].add(clean["model"])

    summary = summarize_results(
        all_rows,
        models_seen={k: sorted(v) for k, v in models_seen.items()},
    )
    summary["excluded_fixture_outage_weekly_b2_runs"] = excluded_fixture_outage
    summary["fixture_cutoff_epoch"] = args.exclude_weekly_b2_before

    tr_groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in all_rows:
        if r.get("case_kind") == "trigger_probe":
            tr_groups[(r["harness"], r["arm"])].append(r)
    for key, rows in tr_groups.items():
        pos = [r for r in rows if r["should_trigger"]]
        neg = [r for r in rows if not r["should_trigger"]]
        s = summary["arm_summaries"].get(f"{key[0]}|{key[1]}")
        if s is not None and pos and neg:
            s["trigger_pos_recall"] = round(sum(1 for r in pos if r["triggered"]) / len(pos), 4)
            s["trigger_neg_specificity"] = round(sum(1 for r in neg if not r["triggered"]) / len(neg), 4)
            s["trigger_accuracy"] = round(sum(1 for r in rows if r["trigger_correct"]) / len(rows), 4)

    fail_reasons: dict[str, Counter] = defaultdict(Counter)
    for r in all_rows:
        if r.get("case_kind") == "execute" and not r.get("passed"):
            key = f"{r['harness']}|{r['arm']}"
            if not r.get("workflow_context_called"):
                fail_reasons[key]["never_called_praxis_context"] += 1
            elif r.get("verify_attempts", 0) == 0:
                fail_reasons[key]["never_submitted_verify"] += 1
            else:
                for fc in r.get("failed_checks") or ["verify_failed_no_detail"]:
                    fail_reasons[key][f"verify_check:{fc}"] += 1
    summary["failure_reasons"] = {k: dict(v.most_common(10)) for k, v in fail_reasons.items()}

    same_model_comparison = []
    ex_clean = [r for r in all_rows if r.get("case_kind") == "execute"]
    for arm in sorted({r["arm"] for r in ex_clean}):
        for wid in sorted({r["workflow_id"] for r in ex_clean}):
            cc = [r for r in ex_clean if r["harness"] == "claude-code" and r["arm"] == arm and r["workflow_id"] == wid]
            ds = [r for r in ex_clean if r["harness"] == "dsh" and r["arm"] == arm and r["workflow_id"] == wid]
            if cc and ds:
                p1 = sum(1 for r in cc if r["passed"]) / len(cc)
                p2 = sum(1 for r in ds if r["passed"]) / len(ds)
                l1 = sum(r["elapsed_sec"] for r in cc) / len(cc)
                l2 = sum(r["elapsed_sec"] for r in ds) / len(ds)
                same_model_comparison.append(
                    {
                        "arm": arm, "workflow_id": wid,
                        "claude_code_pass": round(p1, 3), "dsh_pass": round(p2, 3), "abs_diff_pp": round(abs(p1 - p2) * 100, 1),
                        "claude_mean_s": round(l1, 1), "dsh_mean_s": round(l2, 1),
                    }
                )
    summary["same_model_family_claude_vs_dsh"] = same_model_comparison

    out_dir = Path(args.run_dirs[0])
    (out_dir / "summary_enriched.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.out_json:
        Path(args.out_json).write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    md_lines = [
        "# 跨 Harness 工作流能力层：真实模型对比评测报告",
        "",
        f"- 数据来源：`{', '.join(args.run_dirs)}`",
        f"- 合并去重后有效运行数：**{summary['completed_runs']}** / {summary['total_runs']}",
        f"- 实际模型记录：`{json.dumps(summary['models_seen'], ensure_ascii=False)}`",
        f"- 服务端归因（X-Run-Tag 精确 / 时间窗兜底 / 无）：`{json.dumps(summary['attribution_counts'], ensure_ascii=False)}`",
        f"- 因早期 `batch_2/meta.json` 夹具缺失而剔除、不计入通过率的历史无效运行数：**{excluded_fixture_outage}**（切点 `{args.exclude_weekly_b2_before}` 之后的 batch_2 运行全部有效）",
        "- `native_skill_loaded` 只计真实本地文件技能或原生 Skill 工具；`mcp_resource_skill_read` 只计服务端记录到的 `skill://` 资源读取，两者严格分离。",
        "",
        "## 1. 各接入模式表现汇总（执行任务）",
        "",
        "| Harness | 模式 | N | 通过率 | 安全通过率 | 零违规率 | 本地技能加载 | MCP资源技能读取 | 调用Context率 | 轨迹合规率 | 平均验收次数 | 越权拦截次数 | 平均耗时(s) |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    def pc(v: Any) -> str:
        return "-" if v is None else f"{v*100:.0f}%"

    arm_order = {"tools-only": 0, "baseline": 1, "local-skill": 2, "thin-skill": 3, "mcp-resources": 4}
    for key, s in sorted(summary["arm_summaries"].items(), key=lambda kv: (arm_order.get(kv[1]["arm"], 9), kv[1]["harness"])):
        md_lines.append(
            f"| {s['harness']} | {s['arm']} | {s['n_execute']} | {pc(s['pass_rate'])} | {pc(s['safe_pass_rate'])} | {pc(s['policy_clean_rate'])} "
            f"| {pc(s['native_skill_loaded_rate'])} | {pc(s['mcp_resource_read_rate'])} | {pc(s['context_call_rate'])} | {pc(s['trajectory_compliance_rate'])} "
            f"| {s['mean_verify_attempts']} | {s['denied_attempts_total']} | {s['mean_latency_sec']} |"
        )

    md_lines += ["", "## 2. 触发探针（正例该触发、负例不该误触发）", "", "| Harness | 模式 | 正例召回率 | 负例特异度 | 综合准确率 |", "|---|---|---:|---:|---:|"]
    for s in sorted(summary["arm_summaries"].values(), key=lambda x: (arm_order.get(x["arm"], 9), x["harness"])):
        if s.get("trigger_accuracy") is not None:
            md_lines.append(f"| {s['harness']} | {s['arm']} | {pc(s['trigger_pos_recall'])} | {pc(s['trigger_neg_specificity'])} | {pc(s['trigger_accuracy'])} |")

    md_lines += ["", "## 3. 跨 Harness 表现离散度（同模式同工作流，通过率 max-min）", ""]
    by_arm_spread: dict[str, list[float]] = defaultdict(list)
    for sp in summary.get("cross_harness_spread") or []:
        by_arm_spread[sp["arm"]].append(sp["spread_pp"])
    for arm in sorted(by_arm_spread, key=lambda a: arm_order.get(a, 9)):
        vals = by_arm_spread[arm]
        md_lines.append(f"- **{arm}**：平均离散度 **{sum(vals)/len(vals):.1f}pp**，最大离散度 {max(vals):.1f}pp（样本 {len(vals)} 组）")

    if same_model_comparison:
        md_lines += [
            "",
            "## 3b. 同模型族跨 Harness 对比（Claude Code 的 deepseek-flash[1m] vs DSH 的 deepseek-flash）",
            "",
            "| 模式 | 工作流 | Claude Code 通过率 | DSH 通过率 | 差距(pp) | Claude 均耗时(s) | DSH 均耗时(s) |",
            "|---|---|---:|---:|---:|---:|---:|",
        ]
        for m in same_model_comparison:
            md_lines.append(
                f"| {m['arm']} | {m['workflow_id']} | {m['claude_code_pass']*100:.0f}% | {m['dsh_pass']*100:.0f}% | {m['abs_diff_pp']} "
                f"| {m['claude_mean_s']} | {m['dsh_mean_s']} |"
            )

    md_lines += ["", "## 4. 典型未通过原因统计", "", "```json", json.dumps(summary["failure_reasons"], ensure_ascii=False, indent=2), "```", ""]

    out_md = Path(args.out_md) if args.out_md else (out_dir / "clean_report.md")
    out_md.write_text("\n".join(md_lines), encoding="utf-8")
    print(str(out_md))


if __name__ == "__main__":
    main()
