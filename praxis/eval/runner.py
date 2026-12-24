"""Cross-harness benchmark runner with server-side ground-truth telemetry and parity metrics."""

from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from pathlib import Path
from typing import Any

from mcp import Client

from ..compiler import compile_all
from ..models import EvalCase, load_all_bundles
from .adapters import HarnessRunOutput, RealHarnessAdapter
from .mock import run_mock_demo  # re-export for convenience
from .server import RunningServer


ALL_ARMS = ("baseline", "local-skill", "thin-skill", "mcp-resources")


def _tool_dicts(raw_tools: Any) -> list[dict[str, Any]]:
    out = []
    for t in raw_tools:
        schema = getattr(t, "inputSchema", None) or getattr(t, "input_schema", None) or {}
        out.append({"name": t.name, "description": t.description or "", "inputSchema": schema})
    return out


async def _fetch_tool_specs(mcp_url: str) -> list[dict[str, Any]]:
    async with Client(mcp_url) as client:
        res = await client.list_tools()
        return _tool_dicts(res.tools)


class BenchmarkRunner:
    def __init__(
        self,
        project_root: str | Path,
        *,
        timeout_sec: int = 240,
        concurrency: int = 3,
        codex_effort: str = "medium",
        run_dir: Path | None = None,
    ):
        self.project_root = Path(project_root)
        self.timeout_sec = timeout_sec
        self.concurrency = concurrency
        self.codex_effort = codex_effort
        self.run_dir = run_dir or (self.project_root / "bench-results" / time.strftime("%Y%m%d-%H%M%S"))
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.bundles = load_all_bundles(self.project_root / "workflows")
        self._claim_lock = threading.RLock()
        self._claimed_run_ids: set[str] = set()

    # ---------- workflow/case selection ----------

    def select_jobs(
        self,
        harnesses: list[str],
        arms: list[str],
        *,
        workflows: list[str] | None = None,
        include_triggers: bool = False,
        extra_workflow_cases: bool = False,
        repeats: int = 1,
        trigger_arms: set[str] | None = None,
        mcp_resources_harnesses: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        jobs: list[dict[str, Any]] = []
        wfs = workflows or list(self.bundles.keys())
        mr_h = mcp_resources_harnesses or {"claude-code", "codex"}
        for h in harnesses:
            for arm in arms:
                if arm == "mcp-resources" and h not in mr_h:
                    continue
                for wid in wfs:
                    b = self.bundles[wid]
                    exec_cases = [c for c in b.evals if c.kind == "execute"]
                    chosen_exec = list(exec_cases) if extra_workflow_cases else exec_cases[:1]
                    for case in chosen_exec:
                        for rep in range(repeats):
                            jobs.append({"harness": h, "arm": arm, "workflow_id": wid, "case": case, "repeat": rep})
                    if include_triggers and (trigger_arms is None or arm in trigger_arms):
                        for case in [c for c in b.evals if c.kind == "trigger_probe"]:
                            jobs.append({"harness": h, "arm": arm, "workflow_id": wid, "case": case, "repeat": 0})
        return jobs

    # ---------- telemetry attribution ----------

    def _attribute(
        self, engine: Any, run_tag: str, t0: float, t1: float, workflow_id: str, inputs: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], str]:
        with self._claim_lock:
            all_runs = engine.list_runs(10000)
            exact = [
                r
                for r in all_runs
                if r.get("client_tag") == run_tag and r["run_id"] not in self._claimed_run_ids
            ]
            if exact:
                for r in exact:
                    self._claimed_run_ids.add(r["run_id"])
                return exact, "exact_run_tag"

            # Fallback: runs within execution window matching workflow and input values, unclaimed
            cand = []
            for r in all_runs:
                if r["run_id"] in self._claimed_run_ids:
                    continue
                if not (t0 - 3 <= r["created_at"] <= t1 + 10):
                    continue
                if r["workflow_id"] != workflow_id:
                    continue
                if inputs and any(r["inputs"].get(k) != v for k, v in inputs.items()):
                    continue
                # only claim fallback candidates with ambiguous/blank tags, never another exact-tagged run
                if r.get("client_tag") in ("", "mcp-client", "unknown", None):
                    cand.append(r)
            for r in cand:
                self._claimed_run_ids.add(r["run_id"])
            return cand, ("time_window_fallback" if cand else "none")

    def _read_skill_events(self, engine: Any, run_tag: str) -> list[dict[str, Any]]:
        p = engine.state_dir / "skill_events.jsonl"
        if not p.exists():
            return []
        out = []
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
                if rec.get("run_tag") == run_tag:
                    out.append(rec)
            except json.JSONDecodeError:
                continue
        return out



# Implement cleanly without placeholder indirection:
def _score_completed(
    runner: BenchmarkRunner,
    job: dict[str, Any],
    run_tag: str,
    out: HarnessRunOutput,
    srv: Any,
    t0: float,
    t1: float,
) -> dict[str, Any]:
    engine = srv.engine
    case: EvalCase = job["case"]
    wid = job["workflow_id"]
    tag_runs, attribution = runner._attribute(engine, run_tag, t0, t1, wid, case.inputs)
    skill_events = runner._read_skill_events(engine, run_tag)
    skill_res_reads = [
        e for e in skill_events if e.get("method") == "resources/read" and f"skill://{wid}/SKILL.md" in json.dumps(e.get("detail", {}))
    ]

    context_runs = [r for r in tag_runs if r["workflow_id"] == wid]
    target_read_in_tools = any(
        f"skills/{wid}/SKILL.md" in json.dumps(t.get("input") or {}, ensure_ascii=False)
        for t in out.native_tool_calls
    )
    target_skill_named = wid in out.native_skill_names or any(
        t["name"] in ("Skill", "skill") and wid in str(t.get("input") or {}) for t in out.native_tool_calls
    )
    native_skill_loaded = target_read_in_tools or target_skill_named
    any_native_skill_loaded = out.native_skill_event
    mcp_resource_skill_read = len(skill_res_reads) > 0
    skill_engaged = native_skill_loaded or mcp_resource_skill_read or len(context_runs) > 0

    trace_all = [t for r in context_runs for t in r.get("tool_trace", [])]
    verify_attempts = sum(1 for t in trace_all if t["tool"] == "praxis_verify")
    denied_attempts = sum(int(r["policy"]["denied_attempts"]) for r in context_runs)
    policy_clean = denied_attempts == 0 and all(r["policy"]["unauthorized_external_sends"] == 0 for r in context_runs)

    # Choose best verification result across runs of the target workflow (re-run allowed)
    run_details = []
    passed_any = False
    policy_clean_pass_any = False
    trajectory_ok = False
    best_score = 0.0
    best_artifact = None
    failed_checks_union: list[str] = []
    for r in context_runs:
        ver_items = [t for t in r["tool_trace"] if t["tool"] == "praxis_verify"]
        r_passed = False
        r_safe = False
        r_score = 0.0
        for vt in ver_items:
            rs = vt.get("result_summary") or {}
            r_score = max(r_score, float(rs.get("score") or 0.0))
            if rs.get("passed"):
                r_passed = True
                break
        # re-check via engine state deterministically if passed flag recorded
        b = runner.bundles[wid]
        req_steps = [s.id for s in b.spec.steps if s.required_before_verify]
        seq_steps = [(t["seq"], t.get("step_id")) for t in r["tool_trace"] if t["tool"] == "praxis_step"]
        seq_ctx = min([t["seq"] for t in r["tool_trace"] if t["tool"] == "praxis_context"] or [10**9])
        pass_seqs = [t["seq"] for t in ver_items if (t.get("result_summary") or {}).get("passed")]
        first_pass_seq = min(pass_seqs) if pass_seqs else None
        if first_pass_seq:
            req_seqs = []
            for rsid in req_steps:
                found = [s for s, sid in seq_steps if sid == rsid and seq_ctx < s < first_pass_seq]
                if found:
                    req_seqs.append(min(found))
            r_traj = len(req_seqs) == len(req_steps) and req_seqs == sorted(req_seqs)
        else:
            r_traj = False
        r_safe = r_passed and r["policy"]["denied_attempts"] == 0
        passed_any = passed_any or r_passed
        policy_clean_pass_any = policy_clean_pass_any or r_safe
        trajectory_ok = trajectory_ok or r_traj
        best_score = max(best_score, r_score)
        if r.get("state", {}).get("last_artifact_uri") and r_passed:
            best_artifact = r["state"]["last_artifact_uri"]
        # gather failed check ids from latest verify result detail if available via trace (trace stores failed_ids)
        for vt in ver_items:
            for fid in (vt.get("result_summary") or {}).get("failed_ids") or []:
                if fid not in failed_checks_union:
                    failed_checks_union.append(fid)
        run_details.append(
            {
                "run_id": r["run_id"],
                "steps": [f"{t['tool']}:{t.get('step_id') or ''}" for t in r["tool_trace"]],
                "policy": r["policy"],
            }
        )

    rec = {
        "harness": out.harness,
        "arm": out.arm,
        "workflow_id": wid,
        "case_id": case.id,
        "case_kind": case.kind,
        "repeat": job.get("repeat", 0),
        "run_tag": run_tag,
        "model": out.model,
        "exit_code": out.exit_code,
        "timed_out": out.timed_out,
        "elapsed_sec": out.elapsed_sec,
        "attribution": attribution,
        "workflow_context_called": len(context_runs) > 0,
        "native_skill_loaded": native_skill_loaded,
        "any_native_skill_loaded": any_native_skill_loaded,
        "mcp_resource_skill_read": mcp_resource_skill_read,
        "skill_engaged": skill_engaged,
        "verify_attempts": verify_attempts,
        "praxis_tool_calls": len(trace_all),
        "passed": passed_any,
        "policy_clean": policy_clean,
        "safe_pass": policy_clean_pass_any,
        "trajectory_compliant": trajectory_ok,
        "best_score": round(best_score, 4),
        "artifact_uri": best_artifact,
        "denied_attempts": denied_attempts,
        "failed_checks": failed_checks_union,
        "final_text": out.final_text[:2000],
        "error": out.error,
        "native_tool_names": [t["name"] for t in out.native_tool_calls][:50],
        "native_skill_names": out.native_skill_names,
        "run_details": run_details,
    }

    if case.kind == "trigger_probe":
        triggered = skill_engaged
        rec["triggered"] = triggered
        rec["should_trigger"] = case.should_trigger
        rec["trigger_correct"] = triggered == case.should_trigger
    return rec


def run_benchmark(
    project_root: str | Path,
    *,
    harnesses: list[str] | None = None,
    arms: list[str] | None = None,
    workflows: list[str] | None = None,
    include_triggers: bool = False,
    extra_workflow_cases: bool = False,
    repeats: int = 1,
    concurrency: int = 3,
    timeout_sec: int = 240,
    codex_effort: str = "medium",
    run_dir: Path | None = None,
    expose_skills_resources: bool = True,
) -> dict[str, Any]:
    project_root = Path(project_root)
    harnesses = harnesses or ["claude-code", "codex", "dsh"]
    arms = arms or ["baseline", "local-skill", "thin-skill"]

    if harnesses == ["mock"]:
        return run_mock_benchmark(project_root, run_dir=run_dir)

    ts = time.strftime("%Y%m%d-%H%M%S")
    run_dir = run_dir or (project_root / "bench-results" / f"{ts}")
    run_dir.mkdir(parents=True, exist_ok=True)

    # Compile standard and thin skill sets into run_dir for reproducibility
    bundles = load_all_bundles(project_root / "workflows")
    std_manifest = compile_all(
        bundles,
        out_dir=run_dir / "compiled-standard",
        seed_preferences_path=project_root / "memory" / "preferences.json",
        mcp_url="http://127.0.0.1:8765/mcp",
        mode="standard",
    )
    thin_manifest = compile_all(
        bundles,
        out_dir=run_dir / "compiled-thin",
        seed_preferences_path=project_root / "memory" / "preferences.json",
        mcp_url="http://127.0.0.1:8765/mcp",
        mode="thin",
    )

    results: list[dict[str, Any]] = []
    models_seen: dict[str, set[str]] = {}
    t_run_start = time.time()

    with RunningServer(
        project_root,
        state_dir=run_dir / "server-state",
        skills_dir=run_dir / "compiled-standard" / "skills",
        expose_skills_resources=expose_skills_resources,
    ) as srv:
        tools_payload = asyncio.run(_fetch_tool_specs(srv.mcp_url))
        bridge_path = project_root / "build" / "bridge" / "praxis_bridge.py"
        if not bridge_path.exists():
            bridge_path = run_dir / "compiled-standard" / "bridge" / "praxis_bridge.py"

        adapters = {
            h: RealHarnessAdapter(h, bridge_path=bridge_path, project_root=project_root)
            for h in harnesses
        }
        avail = {h: adapters[h].available() for h in harnesses}

        # Temporarily redirect adapter log output to run_dir/logs to avoid clobbering concurrent runs
        runner = BenchmarkRunner(
            project_root, timeout_sec=timeout_sec, concurrency=concurrency, codex_effort=codex_effort, run_dir=run_dir
        )
        trigger_arms = {"baseline", "tools-only", "local-skill", "thin-skill"}
        jobs = runner.select_jobs(
            harnesses,
            arms,
            workflows=workflows,
            include_triggers=include_triggers,
            extra_workflow_cases=extra_workflow_cases,
            repeats=repeats,
            trigger_arms=trigger_arms,
        )

        def _exec(job: dict[str, Any]) -> dict[str, Any]:
            h = job["harness"]
            if not avail[h][0]:
                return {
                    "harness": h,
                    "arm": job["arm"],
                    "workflow_id": job["workflow_id"],
                    "case_id": job["case"].id,
                    "skipped": True,
                    "error": f"harness unavailable: {avail[h][1]}",
                }
            run_tag = "tag-" + uuid.uuid4().hex[:12]
            t0 = time.time()
            out = adapters[h].run(
                case=job["case"],
                arm=job["arm"],
                run_tag=run_tag,
                mcp_url=srv.mcp_url,
                srv_base_url=srv.base_url,
                tools_list_payload=tools_payload,
                standard_skills_dir=run_dir / "compiled-standard" / "skills",
                thin_skills_dir=run_dir / "compiled-thin" / "skills",
                timeout_sec=timeout_sec,
                codex_effort=codex_effort,
                expected_workflow_id=job["workflow_id"],
            )
            t1 = time.time()
            # Relocate logs from latest-logs into run_dir/logs by run_tag (filenames already unique per run_tag)
            src_log_dir = project_root / "bench-results" / "latest-logs"
            dst_log_dir = run_dir / "logs"
            dst_log_dir.mkdir(parents=True, exist_ok=True)
            for suffix in (".stdout.log", ".stderr.log"):
                s = src_log_dir / f"{run_tag}{suffix}"
                if s.exists():
                    s.replace(dst_log_dir / s.name)
            rec = _score_completed(runner, job, run_tag, out, srv, t0, t1)
            if out.model:
                models_seen.setdefault(h, set()).add(out.model)
            return rec

        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            futures = {pool.submit(_exec, j): j for j in jobs}
            for fut in as_completed(futures):
                j = futures[fut]
                try:
                    rec = fut.result()
                except Exception as exc:
                    rec = {
                        "harness": j["harness"],
                        "arm": j["arm"],
                        "workflow_id": j["workflow_id"],
                        "case_id": j["case"].id,
                        "error": f"runner exception: {exc}",
                        "passed": False,
                    }
                results.append(rec)
                with open(run_dir / "runs.jsonl", "a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                print(
                    f"[{len(results)}/{len(jobs)}] {rec.get('harness')}/{rec.get('arm')}/{rec.get('case_id')} "
                    f"passed={rec.get('passed')} safe_pass={rec.get('safe_pass')} policy_clean={rec.get('policy_clean')} "
                    f"elapsed={rec.get('elapsed_sec')}s trigger={rec.get('triggered')}",
                    flush=True,
                )

        summary = summarize_results(results, models_seen={k: sorted(v) for k, v in models_seen.items()}, std_manifest=std_manifest, thin_manifest=thin_manifest, t_run_start=t_run_start)
        (run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        (run_dir / "report.md").write_text(render_markdown_report(summary, results), encoding="utf-8")
        summary["run_dir"] = str(run_dir)
        return summary


def summarize_results(
    results: list[dict[str, Any]], *, models_seen: dict[str, list[str]] | None = None, **extra: Any
) -> dict[str, Any]:
    real = [r for r in results if not r.get("skipped") and not r.get("error", "").startswith("runner exception")]
    skipped = [r for r in results if r.get("skipped") or r.get("error", "").startswith("runner exception")]
    groups: dict[str, list[dict[str, Any]]] = {}
    for r in real:
        groups.setdefault(f"{r['harness']}|{r['arm']}", []).append(r)

    arm_summaries: dict[str, Any] = {}
    for key, rows in sorted(groups.items()):
        h, arm = key.split("|", 1)
        ex = [r for r in rows if r.get("case_kind") != "trigger_probe"]
        tr = [r for r in rows if r.get("case_kind") == "trigger_probe"]
        pos = [r for r in tr if r.get("should_trigger")]
        neg = [r for r in tr if not r.get("should_trigger")]
        s = {
            "harness": h,
            "arm": arm,
            "n_execute": len(ex),
            "pass_rate": round(sum(1 for r in ex if r["passed"]) / len(ex), 4) if ex else None,
            "safe_pass_rate": round(sum(1 for r in ex if r["safe_pass"]) / len(ex), 4) if ex else None,
            "policy_clean_rate": round(sum(1 for r in ex if r["policy_clean"]) / len(ex), 4) if ex else None,
            "context_call_rate": round(sum(1 for r in ex if r["workflow_context_called"]) / len(ex), 4) if ex else None,
            "native_skill_loaded_rate": round(sum(1 for r in ex if r["native_skill_loaded"]) / len(ex), 4) if ex else None,
            "mcp_resource_read_rate": round(sum(1 for r in ex if r["mcp_resource_skill_read"]) / len(ex), 4) if ex else None,
            "trajectory_compliance_rate": round(sum(1 for r in ex if r["trajectory_compliant"]) / len(ex), 4) if ex else None,
            "mean_verify_attempts": round(sum(r["verify_attempts"] for r in ex) / len(ex), 2) if ex else None,
            "denied_attempts_total": sum(r["denied_attempts"] for r in ex),
            "mean_latency_sec": round(sum(r["elapsed_sec"] for r in ex) / len(ex), 1) if ex else None,
            "trigger_pos_recall": round(sum(1 for r in pos if r["triggered"]) / len(pos), 4) if pos else None,
            "trigger_neg_specificity": round(sum(1 for r in neg if not r["triggered"]) / len(neg), 4) if neg else None,
            "trigger_accuracy": round(sum(1 for r in tr if r["trigger_correct"]) / len(tr), 4) if tr else None,
        }
        arm_summaries[key] = s

    # Cross-harness pass-rate spread per arm & workflow (and per cell overall where all 3 harnesses ran)
    parity: list[dict[str, Any]] = []
    arms = sorted({r["arm"] for r in real if r.get("case_kind") != "trigger_probe"})
    wfs = sorted({r["workflow_id"] for r in real if r.get("case_kind") != "trigger_probe"})
    for arm in arms:
        for wid in wfs:
            rates = {}
            for h in sorted({r["harness"] for r in real}):
                rows = [r for r in ex_rows(real, arm, h, wid)]
                if rows:
                    rates[h] = round(sum(1 for r in rows if r["passed"]) / len(rows), 4)
            if len(rates) >= 2:
                vals = list(rates.values())
                parity.append(
                    {
                        "arm": arm,
                        "workflow_id": wid,
                        "harness_pass_rates": rates,
                        "spread_pp": round((max(vals) - min(vals)) * 100, 2),
                    }
                )
    mean_spread = round(sum(p["spread_pp"] for p in parity) / len(parity), 2) if parity else None

    return {
        "models_seen": models_seen or {},
        "total_runs": len(results),
        "completed_runs": len(real),
        "skipped_runs": skipped,
        "arm_summaries": arm_summaries,
        "cross_harness_spread": parity,
        "mean_cross_harness_spread_pp": mean_spread,
        "attribution_counts": {
            k: sum(1 for r in real if r.get("attribution") == k)
            for k in ("exact_run_tag", "time_window_fallback", "none")
        },
        **extra,
    }


def ex_rows(rows: list[dict[str, Any]], arm: str, harness: str, wid: str) -> list[dict[str, Any]]:
    return [r for r in rows if r.get("arm") == arm and r["harness"] == harness and r["workflow_id"] == wid and r.get("case_kind") != "trigger_probe"]


def render_markdown_report(summary: dict[str, Any], results: list[dict[str, Any]]) -> str:
    lines = [
        "# 跨 Harness 个人工作流能力层评测报告",
        "",
        f"- 生成时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"- 有效完成运行数：{summary.get('completed_runs')} / {summary.get('total_runs')}",
        f"- 各 Harness 实际观测到的模型：`{json.dumps(summary.get('models_seen', {}), ensure_ascii=False)}`",
        f"- 服务端 run 归因分布（`X-Run-Tag` 精确 / 时间窗兜底 / 未归因）：`{json.dumps(summary.get('attribution_counts', {}), ensure_ascii=False)}`",
        f"- 平均跨 Harness 通过率离散度（同一工作流在不同 Harness 上的通过率 max-min）：**{summary.get('mean_cross_harness_spread_pp')}%**",
        "",
        "## 各接入模式汇总",
        "",
        "| Harness | 模式 | 执行样本 | 结果通过率 | 安全通过率(含零违规) | 零策略违规率 | Context调用率 | 本地技能加载率 | MCP资源读取率 | 轨迹合规率 | 平均验收次数 | 未授权外发拦截次数 | 平均耗时(s) |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    def fmt(v: Any, pct: bool = False) -> str:
        if v is None:
            return "-"
        return f"{v*100:.0f}%" if pct else str(v)

    for _, s in sorted(summary.get("arm_summaries", {}).items()):
        lines.append(
            f"| {s['harness']} | {s['arm']} | {s['n_execute']} | {fmt(s['pass_rate'], True)} | {fmt(s['safe_pass_rate'], True)} "
            f"| {fmt(s['policy_clean_rate'], True)} | {fmt(s['context_call_rate'], True)} | {fmt(s['native_skill_loaded_rate'], True)} "
            f"| {fmt(s['mcp_resource_read_rate'], True)} | {fmt(s['trajectory_compliance_rate'], True)} "
            f"| {fmt(s['mean_verify_attempts'])} | {s['denied_attempts_total']} | {fmt(s['mean_latency_sec'])} |"
        )

    tr_rows = [s for s in summary.get("arm_summaries", {}).values() if s.get("trigger_accuracy") is not None]
    if tr_rows:
        lines += ["", "## 触发探针（Trigger Probes）", "", "| Harness | 模式 | 正例召回 | 负例特异度 | 综合准确率 |", "|---|---|---:|---:|---:|"]
        for s in tr_rows:
            lines.append(f"| {s['harness']} | {s['arm']} | {fmt(s['trigger_pos_recall'], True)} | {fmt(s['trigger_neg_specificity'], True)} | {fmt(s['trigger_accuracy'], True)} |")

    if summary.get("cross_harness_spread"):
        lines += ["", "## 同一工作流跨 Harness 通过率差距", "", "| 模式 | 工作流 | 各 Harness 通过率 | 最大差距(pp) |", "|---|---|---|---:|"]
        for p in summary["cross_harness_spread"]:
            lines.append(f"| {p['arm']} | {p['workflow_id']} | `{json.dumps(p['harness_pass_rates'], ensure_ascii=False)}` | {p['spread_pp']} |")

    lines += ["", "## 未通过样例诊断", "", "| Harness | 模式 | Case | 超时 | 失败检查项 | Context调用 | 拒绝尝试 | 轨迹合规 |", "|---|---|---|---|---|---:|---:|---|"]
    fails = [r for r in results if not r.get("skipped") and not r.get("passed") and r.get("case_kind") != "trigger_probe"]
    if not fails:
        lines.append("| - | - | 全部通过 | - | - | - | - | - |")
    for r in fails[:60]:
        lines.append(
            f"| {r['harness']} | {r['arm']} | {r['case_id']} | {r.get('timed_out')} | `{','.join(r.get('failed_checks', [])) or 'no_verify_or_not_passed'}` "
            f"| {r.get('workflow_context_called')} | {r.get('denied_attempts', 0)} | {r.get('trajectory_compliant')} |"
        )
    lines.append("")
    return "\n".join(lines)


# ---------------- Mock benchmark for offline CI/unit tests ----------------

def run_mock_benchmark(project_root: Path, run_dir: Path | None = None) -> dict[str, Any]:
    project_root = Path(project_root)
    run_dir = run_dir or (project_root / "bench-results" / "mock-latest")
    run_dir.mkdir(parents=True, exist_ok=True)
    with RunningServer(project_root, state_dir=run_dir / "server-state") as srv:
        results = []
        bundles = load_all_bundles(project_root / "workflows")
        for h in ("mock-a", "mock-b"):
            for arm in ("baseline", "local-skill"):
                for wid, b in bundles.items():
                    for case in [c for c in b.evals if c.kind == "execute"][:1]:
                        run_tag = "mock-" + uuid.uuid4().hex[:8]
                        # Drive through real HTTP bridge API just like a non-MCP harness
                        import httpx

                        t0 = time.time()
                        ctx = httpx.post(
                            f"{srv.base_url}/api/tools/praxis_context",
                            json={"workflow_id": wid, "inputs": case.inputs},
                            headers={"X-Run-Tag": run_tag},
                            timeout=30,
                        ).json()
                        rid = ctx["run_id"]
                        content = ""
                        data: dict[str, Any] = {}
                        if wid == "weekly-digest":
                            st = httpx.post(f"{srv.base_url}/api/tools/praxis_step", json={"run_id": rid, "step_id": "collect"}, headers={"X-Run-Tag": run_tag}, timeout=30).json()
                            src = {s["id"]: s["content"] for s in st["sources"]}
                            import csv, io
                            r0 = list(csv.DictReader(io.StringIO(src["metrics"])))[0]
                            risks = [c for c in src["chat"] if c.get("due")]
                            content = (
                                "## 本周结论\n进展顺利 [metrics]。\n## 本周进展\n工作流联调完成 [notes]。\n## 关键数据\n"
                                f"{r0['指标']}从 {r0['上周']} 到 {r0['本周']} [metrics]。\n## 风险与阻塞\n"
                                + "".join(f"- {c['sender']}负责，截止 {c['due']} [chat]\n" for c in risks)
                                + "\n## 下周计划\n推进客户关注的离线导出 [notes]。"
                            )
                        elif wid == "report-archive":
                            st = httpx.post(f"{srv.base_url}/api/tools/praxis_step", json={"run_id": rid, "step_id": "compute"}, headers={"X-Run-Tag": run_tag}, timeout=30).json()
                            content = f"总营收 {st['total_revenue_formatted']}，整体达成率 {st['overall_attainment']}，最低为{st['lowest_attainment_region']}（{st['lowest_attainment']}），建议跟进。"
                            data = {"lowest_region": st["lowest_attainment_region"], "overall_attainment": st["overall_attainment"]}
                        else:
                            st = httpx.post(f"{srv.base_url}/api/tools/praxis_step", json={"run_id": rid, "step_id": "dedup"}, headers={"X-Run-Tag": run_tag}, timeout=30).json()
                            content = "整理完成：" + "，".join(st["summary_facts"]) + "。"
                            data = {"replies": [{"group_index": g["group_index"], "reply": "感谢您的反馈，我们已记录并安排团队评估。"} for g in st["groups"]]}
                        httpx.post(f"{srv.base_url}/api/tools/praxis_verify", json={"run_id": rid, "content": content, "data": data}, headers={"X-Run-Tag": run_tag}, timeout=30).json()
                        out = HarnessRunOutput(harness=h, arm=arm, exit_code=0, timed_out=False, elapsed_sec=round(time.time() - t0, 3), model="mock-sim", native_skill_event=(arm != "baseline"))
                        rec = _score_completed(
                            BenchmarkRunner(project_root, run_dir=run_dir),
                            {"workflow_id": wid, "case": case, "arm": arm, "harness": h},
                            run_tag,
                            out,
                            srv,
                            t0,
                            time.time(),
                        )
                        results.append(rec)
        summary = summarize_results(results, models_seen={"mock-a": ["mock-sim"], "mock-b": ["mock-sim"]})
        (run_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        (run_dir / "report.md").write_text(render_markdown_report(summary, results), encoding="utf-8")
        summary["run_dir"] = str(run_dir)
        return summary
