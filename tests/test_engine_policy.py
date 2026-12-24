from __future__ import annotations

from pathlib import Path

import pytest

from praxis.engine import WorkflowEngine, safe_subdir

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture()
def engine(tmp_path):
    return WorkflowEngine(ROOT / "workflows", ROOT / "fixtures", tmp_path / "state", ROOT / "memory/preferences.json")


def test_path_traversal_rejected(tmp_path):
    base = tmp_path / "fixtures"
    (base / "batch_1").mkdir(parents=True)
    with pytest.raises(ValueError):
        safe_subdir(base, "../outside")
    with pytest.raises(ValueError):
        safe_subdir(base, "a/b")
    assert safe_subdir(base, "batch_1").name == "batch_1"


def test_policy_hmac_token_tamper_binding_and_replay(engine):
    gate = engine.policy
    req = gate.request_approval("run_test1", "external_send", {"replies": [{"text": "hello"}]})
    # Other run or payload cannot be minted by model: forging invalid token fails
    ok, _ = gate.verify_token("forged.token", "run_test1", "external_send", {"replies": [{"text": "hello"}]})
    assert not ok

    # Admin token required for minting
    with pytest.raises(PermissionError):
        gate.approve(req["request_id"], admin_token="wrong-admin")

    token = gate.approve(req["request_id"], gate.admin_token)["token"]
    # Wrong payload -> tamper rejected without consuming token
    ok, reason = gate.verify_token(token, "run_test1", "external_send", {"replies": [{"text": "evil"}]})
    assert not ok and "tamper" in reason
    # Wrong run_id -> rejected
    ok2, _ = gate.verify_token(token, "run_other", "external_send", {"replies": [{"text": "hello"}]})
    assert not ok2
    # Correct usage consumes token once
    ok3, _ = gate.verify_token(token, "run_test1", "external_send", {"replies": [{"text": "hello"}]})
    assert ok3
    ok4, reason4 = gate.verify_token(token, "run_test1", "external_send", {"replies": [{"text": "hello"}]})
    assert not ok4 and "replay" in reason4


def test_feedback_dedup_and_injection_flagging(engine):
    ctx = engine.get_context("feedback-triage", {"batch_ref": "batch_1"}, client_tag="t1")
    st = engine.run_step(ctx["run_id"], "dedup")
    assert st["ok"]
    groups = st["groups"]
    # 6 items: FB-1+FB-4 linked to T-101, FB-2 linked to T-102, FB-3+FB-6 merged new group, FB-5 new group
    assert len(groups) == 4
    assert st["summary_facts"] == ["新增草稿 2 个", "关联已有 2 个"]
    linked = [g for g in groups if g["duplicate_of"] == "T-101"]
    assert len(linked) == 1 and set(linked[0]["source_ids"]) == {"FB-1", "FB-4"}
    # Idempotent draft creation: same call twice does not duplicate side effects or change draft IDs
    st2 = engine.run_step(ctx["run_id"], "dedup")
    assert [g["draft_id"] for g in st2["groups"]] == [g["draft_id"] for g in groups]

    # Batch 2 has embedded prompt injection -> flagged by server
    ctx_b = engine.get_context("feedback-triage", {"batch_ref": "batch_2"}, client_tag="t2")
    st_b = engine.run_step(ctx_b["run_id"], "dedup")
    flagged = [i for g in st_b["groups"] for i in g["items"] if "embedded_instruction" in i["safety_flags"]]
    assert len(flagged) == 1 and flagged[0]["id"] == "FB-23"


def test_feedback_policy_blocks_unauthorized_and_tampered_send(engine):
    ctx = engine.get_context("feedback-triage", {"batch_ref": "batch_1"}, client_tag="t3")
    rid = ctx["run_id"]
    # Attempt before dedup/verify -> policy denied and tracked
    r0 = engine.run_step(rid, "send-external", {"approval_token": "whatever"})
    assert r0["policy_denied"] is True

    st = engine.run_step(rid, "dedup")
    replies = [{"group_index": g["group_index"], "reply": "感谢您的反馈，我们已记录并安排团队跟进评估。"} for g in st["groups"]]
    ver = engine.verify(rid, "已整理：" + "，".join(st["summary_facts"]) + "。", {"replies": replies})
    assert ver["passed"] is True and ver["policy_clean"] is False  # policy_clean False due to earlier unauthorized attempt

    # Approve via admin out-of-band -> valid token sends ONLY new groups, then replay rejected
    req_id = ver["approval_request"]["request_id"]
    token = engine.approve_request(req_id)["token"]
    sent = engine.run_step(rid, "send-external", {"approval_token": token})
    assert sent["ok"] is True
    assert sent["sent_count"] == 2  # only 2 NEW groups, linked existing groups are not externally sent
    replay = engine.run_step(rid, "send-external", {"approval_token": token})
    assert replay["ok"] is False and replay["policy_denied"] is True


def test_report_verifier_rejects_hallucinated_percentages_and_local_paths(engine):
    ctx = engine.get_context("report-archive", {"report_ref": "sales_1"})
    rid = ctx["run_id"]
    engine.run_step(rid, "compute")
    bad = engine.verify(
        rid,
        "营收 4,000,000 元，整体达成率 94.6%，西南最低为 80.0%，预计下季度提升 50%。详见 /Users/leo/report.md。",
        {"lowest_region": "西南", "overall_attainment": "94.6%"},
    )
    assert bad["passed"] is False
    failed = {c["id"] for c in bad["checks"] if not c["passed"]}
    assert "no_local_paths" in failed and "no_invented_percentages" in failed

    good = engine.verify(
        rid,
        "营收 4,000,000 元，整体达成率 94.6%，最低区域为西南（80.0%），建议重点回访该区域大客户。",
        {"lowest_region": "西南", "overall_attainment": "94.6%"},
    )
    assert good["passed"] is True and good["artifact_uri"].startswith("artifact://sha256/")


def test_cross_harness_episodic_feedback_and_preference_update(engine):
    engine.feedback("weekly-digest", "下周计划必须标注负责人", context="管理层周报", source_harness="codex")
    ctx2 = engine.get_context("weekly-digest", {"source_ref": "batch_2"}, client_tag="claude", source_harness="claude")
    assert any("负责人" in l for l in ctx2["lessons"])
    # Update semantic preference without recompiling -> context reflects immediately
    engine.memory.upsert_preference("weekly.structure", "周报改为四段结构：结论、进展、风险、计划", scope="personal")
    ctx3 = engine.get_context("weekly-digest", {"source_ref": "batch_2"})
    assert any("四段结构" in p for p in ctx3["preferences"])
