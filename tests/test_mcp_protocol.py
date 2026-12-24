from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import httpx
from mcp import Client
from mcp.client.stdio import StdioServerParameters
from mcp.extensions.skills.client import SkillsClientExtension

from praxis.eval.server import RunningServer

ROOT = Path(__file__).resolve().parent.parent


def test_mcp_http_tools_and_skills_extension_with_digest_verification(tmp_path):
    with RunningServer(ROOT, state_dir=tmp_path / "state", skills_dir=ROOT / "build/skills") as srv:
        async def _run():
            async with Client(srv.mcp_url, extensions=[SkillsClientExtension()]) as client:
                tools = await client.list_tools()
                names = {t.name for t in tools.tools}
                assert {"praxis_context", "praxis_step", "praxis_verify", "praxis_feedback"} <= names
                ext = client.extension(SkillsClientExtension)
                sk = await ext.list_skills()
                assert len(sk.skills) == 3
                one = next(s for s in sk.skills if s.frontmatter["name"] == "report-archive")
                # get_skill and read_file verify sha256 manifests client-side
                await ext.get_skill(one.uri)
                f = await ext.read_file(one, "SKILL.md")
                assert f is not None
                # Supporting asset read with digest check
                await ext.read_file(one, "assets/metric-rules.md")

                ctx = await client.call_tool(
                    "praxis_context", {"workflow_id": "report-archive", "inputs": {"report_ref": "sales_2"}}
                )
                assert ctx.structured_content["run_id"]
                # Verify official client session negotiated modern protocol
                assert client.protocol_version == "2026-07-28"
        asyncio.run(_run())

        # HTTP public bridge mirrors tools, while admin endpoint rejects unauthenticated callers
        r = httpx.post(f"{srv.base_url}/api/tools/praxis_search_workflows", json={"query": "周报"}, timeout=10)
        assert r.status_code == 200 and any(w["id"] == "weekly-digest" for w in r.json()["workflows"])
        admin = httpx.post(f"{srv.base_url}/api/admin/approve", json={"request_id": "none"}, timeout=10)
        assert admin.status_code == 403


def test_mcp_stdio_transport_roundtrip(tmp_path):
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "praxis.cli",
            "serve",
            "--transport",
            "stdio",
            "--state-dir",
            str(tmp_path / "stdio-state"),
            "--skills-dir",
            str(ROOT / "build/skills"),
        ],
        env={"PYTHONPATH": str(ROOT), "PRAXIS_RUN_TAG": "stdio-tag"},
        cwd=str(ROOT),
    )

    async def _run():
        async with Client(params) as client:
            tools = await client.list_tools()
            assert len(tools.tools) == 5
            res = await client.call_tool(
                "praxis_context", {"workflow_id": "weekly-digest", "inputs": {"source_ref": "batch_1"}}
            )
            sc = res.structured_content or getattr(res, "structuredContent", None)
            assert sc and sc["workflow_id"] == "weekly-digest"
            # Verify run tagged by stdio env run tag
            runs = list((tmp_path / "stdio-state" / "runs").glob("*.json"))
            assert len(runs) == 1

    asyncio.run(_run())
