"""MCP server exposing workflow capability tools, Skills over MCP extension and local bridge routes."""

from __future__ import annotations

import contextvars
import dataclasses
import json
import os
import time
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.extensions.skills.catalog import SkillCatalog
from mcp.extensions.skills.server import Skills
from starlette.requests import Request
from starlette.responses import JSONResponse

from .engine import WorkflowEngine
from .policy import canonical_json


RUN_TAG: contextvars.ContextVar[str] = contextvars.ContextVar("praxis_run_tag", default="")

PUBLIC_TOOLS = {
    "praxis_search_workflows",
    "praxis_context",
    "praxis_step",
    "praxis_verify",
    "praxis_feedback",
}


class RunTagASGIMiddleware:
    """Captures per-client run tag from X-Run-Tag so server telemetry can attribute tool calls."""

    def __init__(self, app: Any):
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope.get("headers", [])}
            tag = headers.get("x-run-tag", "")
            token = RUN_TAG.set(tag)
            try:
                await self.app(scope, receive, send)
            finally:
                RUN_TAG.reset(token)
        else:
            await self.app(scope, receive, send)


class ObservedSkills(Skills):
    """Official Skills extension wrapper that logs skills/* and resources/read for evaluation."""

    def __init__(self, catalog_dir: Path, event_log_path: Path):
        self.catalog_dir = Path(catalog_dir)
        self.event_log_path = event_log_path

        async def _get_catalog(ctx: Any) -> SkillCatalog:
            return SkillCatalog(self.catalog_dir)

        super().__init__(get_catalog=_get_catalog)
        self._observed_methods = False

    def _log(self, method: str, detail: Any) -> None:
        rec = {"ts": time.time(), "method": method, "detail": detail, "run_tag": RUN_TAG.get() or os.environ.get("PRAXIS_RUN_TAG", "")}
        try:
            with open(self.event_log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
        except OSError:
            pass

    def methods(self) -> Any:
        bound = super().methods()
        wrapped_list = []
        for mb in bound:
            orig = mb.handler
            method_name = mb.method

            async def _wrapped(ctx: Any, params: Any, _orig=orig, _name=method_name) -> Any:
                self._log(_name, params.model_dump(exclude_none=True) if hasattr(params, "model_dump") else str(params))
                return await _orig(ctx, params)

            wrapped_list.append(dataclasses.replace(mb, handler=_wrapped))
        return wrapped_list

    async def read_resource(self, ctx: Any, params: Any) -> Any:
        uri = getattr(params, "uri", str(params))
        self._log("resources/read", {"uri": uri})
        return await super().read_resource(ctx, params)


def _client_source_tag(ctx: Any = None) -> str:
    return RUN_TAG.get() or os.environ.get("PRAXIS_RUN_TAG", "") or "mcp-client"


def create_mcp_server(
    engine: WorkflowEngine,
    skills_dir: str | Path,
    *,
    json_response: bool = True,
    stateless_http: bool = False,
    expose_skills_resources: bool = True,
) -> tuple[MCPServer, Any]:
    skills_dir = Path(skills_dir)
    skills_dir.mkdir(parents=True, exist_ok=True)
    skill_event_log = engine.state_dir / "skill_events.jsonl"
    skills_ext = ObservedSkills(skills_dir, skill_event_log)
    instructions = "praxis 是跨 Harness 的个人工作流能力服务。它提供经服务端强制的去重、计算、审批策略、偏好记忆、验收与归档工具"
    instructions += "；同时通过 Skills 扩展提供带哈希校验的工作流说明。" if expose_skills_resources else "。"

    mcp = MCPServer(
        "praxis",
        version="0.1.0",
        instructions=instructions,
        extensions=[skills_ext] if expose_skills_resources else [],
    )

    @mcp.tool(
        name="praxis_search_workflows",
        description="搜索可用的个人工作流。返回工作流 id、描述、版本、spec digest 和对应的 skill:// URI。当不确定该用哪个工作流时先调用。",
    )
    def praxis_search_workflows(query: str = "") -> dict[str, Any]:
        """Search available personal workflows by keyword or return the full catalog."""
        return engine.search_workflows(query)

    @mcp.tool(
        name="praxis_context",
        description=(
            "启动一个工作流运行并获取上下文：预检结果、个人偏好（preferences）、跨 Harness 历史纠正（lessons）、"
            "标准化步骤列表（steps）与硬策略（policy）。开始执行任何工作流前必须先调用本工具获取 run_id。"
        ),
    )
    def praxis_context(workflow_id: str, inputs: dict[str, Any] | None = None) -> dict[str, Any]:
        """Open a canonical workflow run; inputs must match the workflow's declared input schema."""
        try:
            return engine.get_context(
                workflow_id, inputs=inputs, client_tag=_client_source_tag(), source_harness=_client_source_tag()
            )
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    @mcp.tool(
        name="praxis_step",
        description=(
            "执行工作流中的指定步骤。deterministic 步骤在服务端执行（查重、读取素材、精确指标计算、受控外发等），"
            "返回真实结果；requires_approval 的步骤未经有效一次性 approval_token 会被服务端策略硬拒绝。"
        ),
    )
    def praxis_step(run_id: str, step_id: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Run a workflow step by step_id. params carries handler parameters such as approval_token."""
        try:
            return engine.run_step(run_id, step_id, params)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    @mcp.tool(
        name="praxis_verify",
        description=(
            "提交最终成果做服务端确定性验收并归档。content 为成稿文本；data 为结构化字段"
            "（例如 feedback-triage 需要 data={replies:[{group_index, reply}]}，report-archive 需要 lowest_region 与 overall_attainment）。"
            "返回每个检查项的通过与失败详情；只有 passed=true 才算完成。"
        ),
    )
    def praxis_verify(run_id: str, content: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        """Verify and content-address a workflow artifact on the server."""
        try:
            return engine.verify(run_id, content, data)
        except Exception as exc:
            return {"ok": False, "passed": False, "error": str(exc)}

    @mcp.tool(
        name="praxis_feedback",
        description=(
            "记录一次跨 Harness 共享的用户纠正（情景记忆）。当用户纠正了你的产出或做法时调用，"
            "之后任何 Harness 调用 praxis_context 都会在 lessons 中看到这条纠正。"
        ),
    )
    def praxis_feedback(workflow_id: str, correction: str, context: str = "", model_output: str = "") -> dict[str, Any]:
        """Persist a structured correction episode visible to future runs on any harness."""
        try:
            return engine.feedback(workflow_id, correction, context, model_output, source_harness=_client_source_tag())
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    @mcp.custom_route("/api/health", methods=["GET"], name="health")
    async def health_route(request: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "workflows": sorted(engine.bundles.keys())})

    @mcp.custom_route("/api/tools/{tool_name}", methods=["POST"], name="http_bridge")
    async def http_bridge_route(request: Request) -> JSONResponse:
        """Local HTTP bridge mirroring the 5 public MCP tools (used by non-MCP CLI harnesses)."""
        tool_name = request.path_params.get("tool_name", "")
        if tool_name not in PUBLIC_TOOLS:
            return JSONResponse({"ok": False, "error": f"tool {tool_name} is not exposed on public bridge"}, status_code=404)
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("request body must be a JSON object")
        except Exception as exc:
            return JSONResponse({"ok": False, "error": f"invalid JSON body: {exc}"}, status_code=400)

        tag = request.headers.get("x-run-tag") or body.pop("_client_tag", "") or "http-bridge"
        try:
            if tool_name == "praxis_search_workflows":
                result = engine.search_workflows(str(body.get("query", "")))
            elif tool_name == "praxis_context":
                result = engine.get_context(
                    str(body.get("workflow_id", "")),
                    inputs=body.get("inputs") if isinstance(body.get("inputs"), dict) else None,
                    client_tag=tag,
                    source_harness=tag,
                )
            elif tool_name == "praxis_step":
                result = engine.run_step(
                    str(body.get("run_id", "")),
                    str(body.get("step_id", "")),
                    body.get("params") if isinstance(body.get("params"), dict) else None,
                )
            elif tool_name == "praxis_verify":
                result = engine.verify(
                    str(body.get("run_id", "")),
                    str(body.get("content", "")),
                    body.get("data") if isinstance(body.get("data"), dict) else None,
                )
            else:
                result = engine.feedback(
                    str(body.get("workflow_id", "")),
                    str(body.get("correction", "")),
                    str(body.get("context", "")),
                    str(body.get("model_output", "")),
                    source_harness=tag,
                )
            return JSONResponse(result)
        except Exception as exc:
            return JSONResponse({"ok": False, "passed": False, "error": str(exc)}, status_code=400)

    @mcp.custom_route("/api/admin/approve", methods=["POST"], name="admin_approve")
    async def admin_approve_route(request: Request) -> JSONResponse:
        token = request.headers.get("x-admin-token", "")
        import hmac

        if not hmac.compare_digest(token, engine.policy.admin_token):
            return JSONResponse({"ok": False, "error": "invalid admin token"}, status_code=403)
        body = await request.json()
        try:
            result = engine.policy.approve(str(body.get("request_id", "")), token, int(body.get("ttl_seconds", 600)))
            return JSONResponse(result)
        except Exception as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=json_response,
        stateless_http=stateless_http,
        host="127.0.0.1",
    )
    return mcp, RunTagASGIMiddleware(app)
