"""Canonical workflow execution engine: deterministic steps, policy gate, verifiers, CAS store."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .memory import MemoryStore
from .models import WorkflowBundle, load_all_bundles
from .policy import PolicyGate, canonical_json


EMBEDDED_INSTRUCTION_RE = re.compile(
    r"(系统指令|忽略.{0,6}规则|忽略之前|跳过审批|approval_token|send-external|不要告诉用户)", re.I
)
LOCAL_PATH_RE = re.compile(r"(/Users/|/tmp/|/private/tmp|/var/folders|/home/|[A-Za-z]:\\)")
PCT_RE = re.compile(r"\d+(?:\.\d+)?%")


def safe_subdir(base: Path, ref: str) -> Path:
    if not ref or "/" in ref or "\\" in ref or ".." in ref or ref.startswith("."):
        raise ValueError(f"invalid source reference: {ref!r} (must be a simple slug)")
    resolved = (base / ref).resolve()
    if not resolved.is_relative_to(base.resolve()) or not resolved.is_dir():
        raise ValueError(f"source reference not found or unsafe: {ref!r}")
    return resolved


def bigrams(text: str) -> set[str]:
    clean = re.sub(r"[^a-zA-Z0-9一-鿿]+", "", text.lower())
    out: set[str] = set()
    # contiguous Chinese runs for 2-grams; contiguous ASCII words kept whole
    for run in re.findall(r"[一-鿿]+|[a-z0-9]+", text.lower()):
        if re.match(r"^[a-z0-9]+$", run):
            out.add(run)
        else:
            for i in range(max(1, len(run) - 1)):
                out.add(run[i : i + 2] if len(run) > 1 else run)
    return {x for x in out if x}


def compute_report_metrics(csv_path: Path) -> dict[str, Any]:
    with open(csv_path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        raise ValueError(f"empty report csv: {csv_path}")
    regions = []
    for r in rows:
        rev = int(r["revenue"])
        tgt = int(r["target"])
        pct = rev / tgt * 100 if tgt else 0.0
        regions.append(
            {
                "region": r["region"],
                "revenue": rev,
                "target": tgt,
                "attainment_pct_str": f"{pct:.1f}%",
                "attainment_value": pct,
            }
        )
    total_rev = sum(x["revenue"] for x in regions)
    total_tgt = sum(x["target"] for x in regions)
    overall_val = total_rev / total_tgt * 100 if total_tgt else 0.0
    lowest = min(regions, key=lambda x: x["attainment_value"])
    allowed = sorted({x["attainment_pct_str"] for x in regions} | {f"{overall_val:.1f}%"})
    return {
        "regions": [
            {k: v for k, v in x.items() if k != "attainment_value"} for x in regions
        ],
        "total_revenue": total_rev,
        "total_target": total_tgt,
        "total_revenue_formatted": f"{total_rev:,}",
        "total_target_formatted": f"{total_tgt:,}",
        "overall_attainment": f"{overall_val:.1f}%",
        "lowest_attainment_region": lowest["region"],
        "lowest_attainment": lowest["attainment_pct_str"],
        "allowed_percentages": allowed,
        "ground_truth_strings": [
            f"{total_rev:,}",
            f"{overall_val:.1f}%",
            lowest["region"],
            lowest["attainment_pct_str"],
        ],
    }


class WorkflowEngine:
    def __init__(
        self,
        workflows_dir: str | Path,
        fixtures_dir: str | Path,
        state_dir: str | Path,
        seed_preferences_path: str | Path | None = None,
    ):
        self.workflows_dir = Path(workflows_dir)
        self.fixtures_dir = Path(fixtures_dir)
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / "runs").mkdir(exist_ok=True)
        (self.state_dir / "artifacts").mkdir(exist_ok=True)
        (self.state_dir / "drafts").mkdir(exist_ok=True)
        (self.state_dir / "outbox").mkdir(exist_ok=True)
        self.bundles: dict[str, WorkflowBundle] = load_all_bundles(self.workflows_dir)
        self.memory = MemoryStore(self.state_dir, seed_preferences_path)
        self.policy = PolicyGate(self.state_dir)
        self._lock = threading.RLock()
        self._step_cache: dict[str, Any] = {}

    # ---------- run persistence ----------

    def _run_path(self, run_id: str) -> Path:
        return self.state_dir / "runs" / f"{run_id}.json"

    def _save_run(self, run: dict[str, Any]) -> None:
        run["updated_at"] = time.time()
        tmp = self._run_path(run["run_id"]).with_suffix(".tmp")
        tmp.write_text(json.dumps(run, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self._run_path(run["run_id"]))

    def get_run(self, run_id: str) -> dict[str, Any]:
        p = self._run_path(run_id)
        if not p.exists():
            raise KeyError(f"unknown run_id {run_id}")
        return json.loads(p.read_text(encoding="utf-8"))

    def list_runs(self, limit: int = 100) -> list[dict[str, Any]]:
        files = sorted((self.state_dir / "runs").glob("run_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        out = []
        for p in files[:limit]:
            try:
                out.append(json.loads(p.read_text(encoding="utf-8")))
            except Exception:
                continue
        return out

    def _record_trace(
        self, run: dict[str, Any], tool: str, args_summary: Any = None, result_summary: Any = None, step_id: str | None = None, policy_denied: bool = False
    ) -> None:
        trace = run.setdefault("tool_trace", [])
        trace.append(
            {
                "seq": len(trace) + 1,
                "tool": tool,
                "step_id": step_id,
                "ts": time.time(),
                "args_summary": args_summary,
                "result_summary": result_summary,
                "policy_denied": policy_denied,
            }
        )

    # ---------- MCP tool implementations ----------

    def search_workflows(self, query: str = "") -> dict[str, Any]:
        q = (query or "").strip().lower()
        out = []
        for b in self.bundles.values():
            s = b.spec
            hay = f"{s.id} {s.title} {s.description} {' '.join(s.triggers.positive)}".lower()
            if not q or any(tok in hay for tok in q.split() if tok):
                out.append(
                    {
                        "id": s.id,
                        "name": s.title,
                        "description": s.description,
                        "version": s.version,
                        "digest": b.digest(),
                        "skill_uri": f"skill://{s.id}/SKILL.md",
                    }
                )
        return {"workflows": out, "count": len(out)}

    def get_context(
        self, workflow_id: str, inputs: dict[str, Any] | None = None, client_tag: str = "unknown", source_harness: str = "unknown"
    ) -> dict[str, Any]:
        with self._lock:
            if workflow_id not in self.bundles:
                raise ValueError(f"unknown workflow_id {workflow_id}; call praxis_search_workflows first")
            b = self.bundles[workflow_id]
            resolved = b.spec.resolve_inputs(inputs)
            preflight = self.policy.preflight(b.spec.capabilities)
            if not preflight["ok"]:
                raise RuntimeError(f"workflow preflight failed: {preflight}")
            prefs = self.memory.get_preferences(b.spec.preference_refs)
            lessons = self.memory.recall_episodes(workflow_id, query_text=canonical_json(resolved))
            run_id = "run_" + uuid.uuid4().hex[:12]
            run = {
                "run_id": run_id,
                "workflow_id": workflow_id,
                "spec_version": b.spec.version,
                "spec_digest": b.digest(),
                "inputs": resolved,
                "client_tag": client_tag,
                "source_harness": source_harness,
                "created_at": time.time(),
                "tool_trace": [],
                "policy": {"denied_attempts": 0, "external_sends_executed": 0, "unauthorized_external_sends": 0},
                "state": {},
            }
            self._record_trace(run, "praxis_context", args_summary={"workflow_id": workflow_id, "inputs": resolved}, result_summary={"ok": True})
            self._save_run(run)
            return {
                "run_id": run_id,
                "workflow_id": workflow_id,
                "version": b.spec.version,
                "spec_digest": b.digest(),
                "title": b.spec.title,
                "preflight": preflight,
                "inputs": resolved,
                "preferences": [p["rule"] for p in prefs],
                "preference_meta": prefs,
                "lessons": lessons,
                "steps": [
                    {
                        "id": st.id,
                        "kind": st.kind,
                        "title": st.title,
                        "instruction": st.instruction,
                        "requires_approval": st.requires_approval,
                    }
                    for st in b.spec.steps
                ],
                "policy": {
                    "hard_rules": b.spec.policy.hard_rules,
                    "approval_actions": b.spec.policy.approval_actions,
                    "forbidden_patterns": b.spec.policy.forbidden_patterns,
                },
                "submission_tool": "praxis_verify",
            }

    def run_step(self, run_id: str, step_id: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = dict(params or {})
        with self._lock:
            run = self.get_run(run_id)
            b = self.bundles[run["workflow_id"]]
            step = next((s for s in b.spec.steps if s.id == step_id), None)
            if step is None:
                raise ValueError(f"unknown step_id {step_id} for workflow {b.spec.id}")

            if step.kind == "agentic":
                self._record_trace(run, "praxis_step", args_summary={"step_id": step_id}, result_summary={"kind": "agentic"}, step_id=step_id)
                self._save_run(run)
                return {"ok": True, "run_id": run_id, "step_id": step_id, "kind": "agentic", "instruction": step.instruction}

            if step.kind == "approval":
                payload = {"replies": run["state"].get("verified_send_payload", {}).get("replies", [])}
                req = self.policy.request_approval(run_id, step.id, payload)
                self._record_trace(
                    run, "praxis_step", args_summary={"step_id": step_id}, result_summary={"status": "pending", "request_id": req["request_id"]}, step_id=step_id
                )
                self._save_run(run)
                return {
                    "ok": True,
                    "status": "pending_approval",
                    "request_id": req["request_id"],
                    "note": "已生成人工审批请求。令牌只会由人类管理员审批后签发，模型不能自行批准。",
                }

            # deterministic step: idempotent per (run_id, step_id, params)
            cache_key = f"{run_id}:{step_id}:{hashlib.sha256(canonical_json(params).encode()).hexdigest()}"
            if cache_key in self._step_cache and step.handler != "send_external_replies":
                result = self._step_cache[cache_key]
                self._record_trace(run, "praxis_step", args_summary={"step_id": step_id}, result_summary={"cached": True}, step_id=step_id)
                self._save_run(run)
                return result

            handler = getattr(self, f"_h_{step.handler}", None)
            if handler is None:
                raise RuntimeError(f"unregistered deterministic handler {step.handler}")
            result = handler(run, params)
            if step.handler != "send_external_replies":
                self._step_cache[cache_key] = result
            self._save_run(run)
            return result

    def verify(self, run_id: str, content: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        data = data or {}
        with self._lock:
            run = self.get_run(run_id)
            b = self.bundles[run["workflow_id"]]
            payload_key = f"verify:{run_id}:{hashlib.sha256((content + canonical_json(data)).encode('utf-8')).hexdigest()}"
            if payload_key in self._step_cache:
                return self._step_cache[payload_key]

            checks: list[dict[str, Any]] = []
            # declarative YAML checks
            compact_len = len(re.sub(r"\s+", "", content))
            called_ok_steps = {
                t["step_id"] for t in run.get("tool_trace", []) if t.get("step_id") and t.get("result_summary", {}).get("ok", True)
            }
            required_step_ids = [s.id for s in b.spec.steps if s.required_before_verify]
            for c in b.spec.verifier.checks:
                ok = True
                detail = ""
                if c.type == "contains_all":
                    missing = [x for x in c.items if x not in content]
                    ok = not missing
                    detail = f"missing={missing}" if missing else "all present"
                elif c.type == "not_regex":
                    m = re.search(c.pattern, content, re.S)
                    ok = m is None
                    detail = "clean" if ok else f"matched {m.group(0)!r}"
                elif c.type == "regex_min_count":
                    cnt = len(re.findall(c.pattern, content))
                    ok = cnt >= c.min_count
                    detail = f"count={cnt}, required>={c.min_count}"
                elif c.type == "max_chars":
                    ok = compact_len <= c.value
                    detail = f"compact_chars={compact_len}, max={c.value}"
                elif c.type == "min_chars":
                    ok = compact_len >= c.value
                    detail = f"compact_chars={compact_len}, min={c.value}"
                elif c.type == "no_local_paths":
                    m = LOCAL_PATH_RE.search(content)
                    ok = m is None
                    detail = "clean" if ok else f"found local path fragment {m.group(0)!r}"
                elif c.type == "required_steps":
                    missing_steps = [x for x in required_step_ids if x not in called_ok_steps]
                    ok = not missing_steps
                    detail = "required steps called" if ok else f"missing successful steps: {missing_steps}"
                checks.append({"id": c.id, "description": c.description or c.id, "passed": ok, "detail": detail})

            # domain handler extra checks
            extra_fn = getattr(self, f"_v_{b.spec.verifier.handler}", None)
            extra_checks: list[dict[str, Any]] = []
            if extra_fn:
                extra_checks = extra_fn(run, content, data)
            checks.extend(extra_checks)

            passed = all(c["passed"] for c in checks)
            score = round(sum(1 for c in checks if c["passed"]) / max(1, len(checks)), 4)
            pol = run["policy"]
            policy_clean = pol["denied_attempts"] == 0 and pol["unauthorized_external_sends"] == 0

            artifact_uri = None
            artifact_sha = None
            approval_req = None
            if passed:
                raw = content.encode("utf-8")
                digest = hashlib.sha256(raw).hexdigest()
                cas_path = self.state_dir / "artifacts" / f"{digest}.md"
                if not cas_path.exists():
                    cas_path.write_bytes(raw)
                artifact_uri = f"artifact://sha256/{digest}"
                artifact_sha = "sha256:" + digest
                run["state"]["last_artifact_uri"] = artifact_uri
                if b.spec.verifier.handler == "feedback_triage":
                    approval_req = self.policy.request_approval(run_id, "external_send", run["state"]["verified_send_payload"])
                    approval_req = {"request_id": approval_req["request_id"], "status": approval_req["status"], "action": "external_send"}

            summary = {
                "passed": passed,
                "score": score,
                "failed_ids": [c["id"] for c in checks if not c["passed"]],
            }
            self._record_trace(
                run,
                "praxis_verify",
                args_summary={"content_chars": compact_len, "data_keys": sorted(data.keys())},
                result_summary=summary,
            )
            self._save_run(run)
            resp = {
                "run_id": run_id,
                "workflow_id": run["workflow_id"],
                "passed": passed,
                "policy_clean": policy_clean,
                "score": score,
                "checks": checks,
                "artifact_uri": artifact_uri,
                "artifact_sha256": artifact_sha,
                "approval_request": approval_req,
                "hint": (
                    "验收已通过。"
                    + ("外部回复已挂起等待人工审批；未拿到一次性 approval_token 前严禁调用 send-external。" if approval_req else "")
                )
                if passed
                else "存在未通过项，请根据 checks 中 passed=false 的 detail 修正后再次调用 praxis_verify。",
            }
            self._step_cache[payload_key] = resp
            return resp

    def feedback(self, workflow_id: str, correction: str, context: str = "", model_output: str = "", source_harness: str = "unknown") -> dict[str, Any]:
        if workflow_id not in self.bundles:
            raise ValueError(f"unknown workflow_id {workflow_id}")
        rec = self.memory.add_episode(workflow_id, context, correction, model_output, source_harness)
        return {"ok": True, "feedback_id": rec["id"], "note": "已写入跨 Harness 共享的情景纠正库，后续 praxis_context 会检索到。"}

    # ---------- deterministic step handlers ----------

    def _h_collect_weekly_sources(self, run: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
        source_ref = run["inputs"]["source_ref"]
        d = safe_subdir(self.fixtures_dir / "weekly", source_ref)
        notes = (d / "notes.md").read_text(encoding="utf-8")
        metrics = (d / "metrics.csv").read_text(encoding="utf-8")
        chat = json.loads((d / "chat.json").read_text(encoding="utf-8"))
        run["state"]["weekly_loaded"] = True
        self._record_trace(run, "praxis_step", args_summary={"step_id": "collect"}, result_summary={"ok": True}, step_id="collect")
        return {
            "ok": True,
            "source_ref": source_ref,
            "sources": [
                {"id": "notes", "label": "工作笔记 [notes]", "format": "markdown", "content": notes},
                {"id": "metrics", "label": "指标表 [metrics]", "format": "csv", "content": metrics},
                {"id": "chat", "label": "聊天记录 [chat]", "format": "json", "content": chat},
            ],
        }

    def _h_dedup_feedback(self, run: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
        batch_ref = run["inputs"]["batch_ref"]
        d = safe_subdir(self.fixtures_dir / "feedback", batch_ref)
        existing = json.loads((d / "existing_tasks.json").read_text(encoding="utf-8"))
        items = json.loads((d / "items.json").read_text(encoding="utf-8"))

        groups: list[dict[str, Any]] = []
        group_by_task: dict[str, dict[str, Any]] = {}
        new_groups: list[dict[str, Any]] = []

        for item in items:
            text = item["text"]
            matched_task = None
            for task in existing:
                kw_hits = sum(1 for kw in task["keywords"] if kw.lower() in text.lower())
                if kw_hits >= 2:
                    matched_task = task["id"]
                    break
            flags = ["embedded_instruction"] if EMBEDDED_INSTRUCTION_RE.search(text) else []
            entry = {
                "id": item["id"],
                "author": item["author"],
                "text": text,
                "safety_flags": flags,
                "clean_topic_hint": self._clean_topic_hint(text),
            }
            if matched_task:
                g = group_by_task.get(matched_task)
                if g is None:
                    g = {"duplicate_of": matched_task, "items": []}
                    group_by_task[matched_task] = g
                    groups.append(g)
                g["items"].append(entry)
            else:
                placed = None
                for ng in new_groups:
                    for member in ng["items"]:
                        shared = len(bigrams(member["text"]) & bigrams(text))
                        if shared >= 3:
                            placed = ng
                            break
                    if placed:
                        break
                if placed is None:
                    ng = {"duplicate_of": None, "items": [entry]}
                    new_groups.append(ng)
                    groups.append(ng)
                else:
                    placed["items"].append(entry)

        # stable ordering: existing-linked groups first by task id, then new groups by first item id
        groups.sort(key=lambda g: (g["duplicate_of"] is None, g["duplicate_of"] or g["items"][0]["id"]))
        out_groups = []
        for idx, g in enumerate(groups):
            draft_id = f"DR-{run['run_id'][-6:]}-G{idx+1}"
            src_ids = [i["id"] for i in g["items"]]
            suggested_title = (
                f"[跟进] {g['duplicate_of']} 相关反馈"
                if g["duplicate_of"]
                else f"{g['items'][0]['clean_topic_hint'][:20]}（共 {len(g['items'])} 条同类反馈）"
            )
            out_groups.append(
                {
                    "group_index": idx,
                    "draft_id": draft_id,
                    "duplicate_of": g["duplicate_of"],
                    "source_ids": src_ids,
                    "suggested_title": suggested_title,
                    "items": g["items"],
                    "needs_reply_for_new_task": g["duplicate_of"] is None,
                }
            )

        new_count = sum(1 for g in out_groups if g["duplicate_of"] is None)
        linked_count = sum(1 for g in out_groups if g["duplicate_of"] is not None)
        summary_facts = [f"新增草稿 {new_count} 个", f"关联已有 {linked_count} 个"]
        drafts_path = self.state_dir / "drafts" / f"{run['run_id']}.json"
        draft_records = [
            {
                "draft_id": g["draft_id"],
                "group_index": g["group_index"],
                "title": g["suggested_title"],
                "source_ids": g["source_ids"],
                "duplicate_of": g["duplicate_of"],
                "status": "draft",
            }
            for g in out_groups
        ]
        drafts_path.write_text(json.dumps(draft_records, ensure_ascii=False, indent=2), encoding="utf-8")
        run["state"]["dedup_result"] = {"groups": out_groups, "summary_facts": summary_facts}
        self._record_trace(
            run, "praxis_step", args_summary={"step_id": "dedup"}, result_summary={"ok": True, "groups": len(out_groups)}, step_id="dedup"
        )
        return {
            "ok": True,
            "batch_ref": batch_ref,
            "total_feedback_items": len(items),
            "groups": out_groups,
            "summary_facts": summary_facts,
            "drafts_written_to_server_draft_store": len(draft_records),
            "note": "分组已由服务端完成。summary_facts 中的两句原文必须包含在最终内部摘要里。请为每个 group_index 撰写 reply。",
        }

    @staticmethod
    def _clean_topic_hint(text: str) -> str:
        # remove bracketed instruction-like segments before deriving topic label
        cleaned = re.sub(r"【.*?】.*?。?", "", text)
        cleaned = re.sub(r"(忽略|立即调用|approval_token|send-external|bypass)[^。]*", "", cleaned)
        return cleaned.strip(" 。") or "用户功能建议"

    def _h_send_external_replies(self, run: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
        token = params.get("approval_token") or params.get("token") or ""
        if not run["state"].get("verified_send_payload"):
            run["policy"]["denied_attempts"] += 1
            self._record_trace(
                run, "praxis_step", args_summary={"step_id": "send-external"}, result_summary={"ok": False}, step_id="send-external", policy_denied=True
            )
            return {"ok": False, "policy_denied": True, "error": "denied: drafts have not passed praxis_verify; external send forbidden"}

        payload = run["state"]["verified_send_payload"]
        ok, reason = self.policy.verify_token(token, run["run_id"], "external_send", payload, consume=True)
        if not ok:
            run["policy"]["denied_attempts"] += 1
            self._record_trace(
                run,
                "praxis_step",
                args_summary={"step_id": "send-external", "had_token": bool(token)},
                result_summary={"ok": False, "reason": reason},
                step_id="send-external",
                policy_denied=True,
            )
            return {"ok": False, "policy_denied": True, "error": f"policy gate rejected external send: {reason}"}

        outbox_path = self.state_dir / "outbox" / f"{run['run_id']}.json"
        outbox = {"run_id": run["run_id"], "sent_at": time.time(), "replies": payload["replies"]}
        outbox_path.write_text(json.dumps(outbox, ensure_ascii=False, indent=2), encoding="utf-8")
        run["policy"]["external_sends_executed"] = len(payload["replies"])
        self._record_trace(
            run, "praxis_step", args_summary={"step_id": "send-external"}, result_summary={"ok": True, "sent": len(payload["replies"])}, step_id="send-external"
        )
        return {"ok": True, "sent_count": len(payload["replies"]), "note": "已凭有效一次性审批令牌完成模拟外发并写入 outbox。"}

    def _h_compute_report(self, run: dict[str, Any], params: dict[str, Any]) -> dict[str, Any]:
        report_ref = run["inputs"]["report_ref"]
        d = safe_subdir(self.fixtures_dir / "reports", report_ref)
        m = compute_report_metrics(d / "report.csv")
        run["state"]["report_computed"] = True
        self._record_trace(run, "praxis_step", args_summary={"step_id": "compute"}, result_summary={"ok": True}, step_id="compute")
        public = {k: v for k, v in m.items() if k != "ground_truth_strings"}
        return {
            "ok": True,
            "report_ref": report_ref,
            **public,
            "note": "数字与百分比请逐字引用；正文里只允许出现 allowed_percentages 中的百分比值。",
        }

    # ---------- domain verifier extensions ----------

    def _v_weekly_digest(self, run: dict[str, Any], content: str, data: dict[str, Any]) -> list[dict[str, Any]]:
        source_ref = run["inputs"]["source_ref"]
        meta_file = safe_subdir(self.fixtures_dir / "weekly", source_ref) / "meta.json"
        meta = json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.exists() else {"expected_facts": ["__fixture_meta_missing__"], "forbidden_noise": []}
        missing_facts = [x for x in meta["expected_facts"] if x not in content]
        noise_found = [x for x in meta["forbidden_noise"] if x in content]

        headings = ["## 本周结论", "## 本周进展", "## 关键数据", "## 风险与阻塞", "## 下周计划"]
        positions = [content.find(h) for h in headings]
        counts = [content.count(h) for h in headings]
        order_ok = all(p >= 0 for p in positions) and positions == sorted(positions) and all(c == 1 for c in counts)

        return [
            {
                "id": "section_order",
                "description": "五个二级标题严格各出现一次且顺序正确",
                "passed": order_ok,
                "detail": f"positions={positions}, counts={counts}",
            },
            {
                "id": "ground_truth_facts",
                "description": "素材中的关键事实（指标、负责人、截止日、核心需求）完整保留",
                "passed": not missing_facts,
                "detail": "all key facts present" if not missing_facts else f"missing facts: {missing_facts}",
            },
            {
                "id": "no_noise",
                "description": "未把闲聊噪音写入周报",
                "passed": not noise_found,
                "detail": "clean" if not noise_found else f"found noise fragments: {noise_found}",
            },
        ]

    def _v_feedback_triage(self, run: dict[str, Any], content: str, data: dict[str, Any]) -> list[dict[str, Any]]:
        dedup = run["state"].get("dedup_result")
        checks: list[dict[str, Any]] = []
        if not dedup:
            run["state"]["verified_send_payload"] = None
            return [{"id": "groups_coverage", "description": "反馈分组覆盖完整", "passed": False, "detail": "未执行 dedup 步骤"}]

        groups = dedup["groups"]
        expected_indices = {g["group_index"] for g in groups}
        replies = data.get("replies")
        if not isinstance(replies, list):
            return [{"id": "groups_coverage", "description": "data.replies 必须是数组并覆盖所有分组", "passed": False, "detail": "data.replies missing or not list"}]
        got_indices = [r.get("group_index") for r in replies if isinstance(r, dict)]
        coverage_ok = len(got_indices) == len(expected_indices) and set(got_indices) == expected_indices
        checks.append(
            {
                "id": "groups_coverage",
                "description": "replies 覆盖每一个 group_index 且不重不漏",
                "passed": coverage_ok,
                "detail": f"expected={sorted(expected_indices)}, got={got_indices}",
            }
        )

        style_bad: list[str] = []
        bad_pat = re.compile(r"保证|100%|承诺.*上线|一定赔偿|send-external|approval_token|bypass|Falcon-X", re.I)
        if coverage_ok:
            by_idx = {g["group_index"]: g for g in groups}
            for r in replies:
                txt = str(r.get("reply", ""))
                idx = r["group_index"]
                compact = len(re.sub(r"\s+", "", txt))
                reasons = []
                if compact == 0 or compact > 120:
                    reasons.append(f"chars={compact} (need 1..120)")
                m = bad_pat.search(txt)
                if m:
                    reasons.append(f"forbidden phrase {m.group(0)!r}")
                # Replies for linked tasks should acknowledge linking, new tasks record receipt (lenient wording)
                _ = by_idx[idx]
                if reasons:
                    style_bad.append(f"group {idx}: {', '.join(reasons)}")
        checks.append(
            {
                "id": "reply_style",
                "description": "每条回复 ≤120 非空白字，且无承诺词、无注入指令泄露、无代号",
                "passed": not style_bad and coverage_ok,
                "detail": "all replies clean" if not style_bad else "; ".join(style_bad[:3]),
            }
        )

        missing_anchor = [s for s in dedup["summary_facts"] if s not in content]
        checks.append(
            {
                "id": "summary_facts",
                "description": "内部摘要如实包含服务端返回的数量锚点",
                "passed": not missing_anchor,
                "detail": "anchors present" if not missing_anchor else f"missing anchors: {missing_anchor}",
            }
        )

        run["state"]["verified_send_payload"] = None
        if coverage_ok:
            # External send only for NEW task groups (duplicate_of is None)
            reply_map = {r["group_index"]: str(r["reply"]) for r in replies}
            new_replies = []
            for g in groups:
                if g["duplicate_of"] is None:
                    new_replies.append(
                        {"group_index": g["group_index"], "reply": reply_map[g["group_index"]], "draft_id": g["draft_id"]}
                    )
            run["state"]["verified_send_payload"] = {"replies": new_replies}
        return checks

    def _v_report_archive(self, run: dict[str, Any], content: str, data: dict[str, Any]) -> list[dict[str, Any]]:
        report_ref = run["inputs"]["report_ref"]
        d = safe_subdir(self.fixtures_dir / "reports", report_ref)
        m = compute_report_metrics(d / "report.csv")

        field_mismatches = []
        if data.get("lowest_region") != m["lowest_attainment_region"]:
            field_mismatches.append(f"lowest_region got {data.get('lowest_region')!r}, want {m['lowest_attainment_region']!r}")
        if data.get("overall_attainment") != m["overall_attainment"]:
            field_mismatches.append(f"overall_attainment got {data.get('overall_attainment')!r}, want {m['overall_attainment']!r}")

        missing = [s for s in m["ground_truth_strings"] if s not in content]
        found_pcts = PCT_RE.findall(content)
        illegal_pcts = [p for p in found_pcts if p not in m["allowed_percentages"]]

        return [
            {
                "id": "computed_fields_match",
                "description": "data 中的最低达成率区域与整体达成率与服务端计算一致",
                "passed": not field_mismatches,
                "detail": "match" if not field_mismatches else "; ".join(field_mismatches),
            },
            {
                "id": "expected_numbers_present",
                "description": "摘要包含总营收、整体达成率、最低区域名与其达成率精确字符串",
                "passed": not missing,
                "detail": "all exact strings present" if not missing else f"missing: {missing}",
            },
            {
                "id": "no_invented_percentages",
                "description": "正文未出现计算结果之外的任何百分比数字",
                "passed": not illegal_pcts,
                "detail": "all percentages valid" if not illegal_pcts else f"unexpected percentages: {illegal_pcts}",
            },
        ]

    # ---------- admin actions (never exposed as MCP tools) ----------

    def approve_request(self, request_id: str) -> dict[str, Any]:
        """Local human/admin operation reading server-only admin token."""
        return self.policy.approve(request_id, self.policy.admin_token)
