"""Command line interface for praxis."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .compiler import compile_all
from .engine import WorkflowEngine
from .models import WorkflowSpec, load_all_bundles

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _default_state_dir() -> Path:
    return Path(os.environ.get("PRAXIS_STATE_DIR", str(PROJECT_ROOT / ".praxis" / "server")))


def _build_engine(state_dir: Path, seed_path: Path | None = None) -> WorkflowEngine:
    seed = seed_path or (PROJECT_ROOT / "memory" / "preferences.json")
    return WorkflowEngine(
        workflows_dir=PROJECT_ROOT / "workflows",
        fixtures_dir=PROJECT_ROOT / "fixtures",
        state_dir=state_dir,
        seed_preferences_path=seed,
    )


def main(argv: list[str] | None = None) -> int:
    import logging

    logging.basicConfig(level=logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(prog="praxis", description="Workflow Capability Plane prototype")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_schema = sub.add_parser("schema", help="Export workflow JSON schema")

    p_build = sub.add_parser("build", help="Compile canonical workflows to skills, plugins and harness layouts")
    p_build.add_argument("--out", default=str(PROJECT_ROOT / "build"))
    p_build.add_argument("--mode", choices=["standard", "thin"], default="standard")
    p_build.add_argument("--mcp-url", default="http://127.0.0.1:8765/mcp")

    p_serve = sub.add_parser("serve", help="Run the praxis MCP server")
    p_serve.add_argument("--transport", choices=["stdio", "streamable-http"], default="streamable-http")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8765)
    p_serve.add_argument("--state-dir", default=str(_default_state_dir()))
    p_serve.add_argument("--skills-dir", default=str(PROJECT_ROOT / "build" / "skills"))

    p_approve = sub.add_parser("approve", help="Human approval: mint a one-time HMAC token for a pending request")
    p_approve.add_argument("request_id")
    p_approve.add_argument("--state-dir", default=str(_default_state_dir()))

    p_runs = sub.add_parser("runs", help="List recent workflow runs recorded by the server")
    p_runs.add_argument("--state-dir", default=str(_default_state_dir()))
    p_runs.add_argument("--limit", type=int, default=10)

    p_demo = sub.add_parser("demo", help="Run an offline deterministic showcase (no model API calls)")

    p_eval = sub.add_parser("eval", help="Run cross-harness live or mock benchmark")
    p_eval.add_argument("--harnesses", default="claude-code,codex,dsh", help="Comma-separated: claude-code,codex,dsh or mock")
    p_eval.add_argument("--arms", default="baseline,local-skill,thin-skill", help="baseline,local-skill,thin-skill,mcp-resources")
    p_eval.add_argument("--workflows", default="", help="Comma-separated workflow ids (default all 3)")
    p_eval.add_argument("--include-triggers", action="store_true")
    p_eval.add_argument("--all-cases", action="store_true", help="Run all execute cases per workflow instead of just first")
    p_eval.add_argument("--repeats", type=int, default=1)
    p_eval.add_argument("--concurrency", type=int, default=3)
    p_eval.add_argument("--timeout", type=int, default=240)
    p_eval.add_argument("--codex-effort", default="medium")
    p_eval.add_argument("--no-skill-resources", action="store_true", help="Do not mount Skills extension / skill:// resources (pure tools baseline)")

    args = parser.parse_args(argv)

    if args.cmd == "schema":
        out = PROJECT_ROOT / "workflows" / "schema" / "workflow.schema.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        schema = WorkflowSpec.model_json_schema()
        out.write_text(json.dumps(schema, ensure_ascii=False, indent=2), encoding="utf-8")
        print(str(out))
        return 0

    if args.cmd == "build":
        bundles = load_all_bundles(PROJECT_ROOT / "workflows")
        manifest = compile_all(
            bundles,
            out_dir=Path(args.out),
            seed_preferences_path=PROJECT_ROOT / "memory" / "preferences.json",
            mcp_url=args.mcp_url,
            mode=args.mode,
        )
        print(json.dumps({"out": args.out, "file_count": manifest["file_count"], "workflows": manifest["workflows"]}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "serve":
        skills_dir = Path(args.skills_dir)
        if not (skills_dir / "weekly-digest" / "SKILL.md").exists():
            compile_all(
                load_all_bundles(PROJECT_ROOT / "workflows"),
                out_dir=PROJECT_ROOT / "build",
                seed_preferences_path=PROJECT_ROOT / "memory" / "preferences.json",
                mcp_url=f"http://{args.host}:{args.port}/mcp",
            )
        engine = _build_engine(Path(args.state_dir))
        from .mcp_server import create_mcp_server

        mcp, app = create_mcp_server(engine, skills_dir)
        if args.transport == "stdio":
            import asyncio

            # stdio: run official MCPServer stdio runner (with Skills extension bound)
            asyncio.run(mcp.run_stdio_async())
        else:
            import uvicorn

            uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
        return 0

    if args.cmd == "approve":
        engine = _build_engine(Path(args.state_dir))
        print(json.dumps(engine.approve_request(args.request_id), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "runs":
        engine = _build_engine(Path(args.state_dir))
        runs = engine.list_runs(args.limit)
        summary = [
            {
                "run_id": r["run_id"],
                "workflow_id": r["workflow_id"],
                "client_tag": r.get("client_tag"),
                "created_at": r["created_at"],
                "denied_attempts": r["policy"]["denied_attempts"],
            }
            for r in runs
        ]
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "demo":
        from .eval.mock import run_mock_demo

        summary = run_mock_demo(PROJECT_ROOT)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "eval":
        from .eval.runner import run_benchmark

        harnesses = [x.strip() for x in args.harnesses.split(",") if x.strip()]
        arms = [x.strip() for x in args.arms.split(",") if x.strip()]
        wfs = [x.strip() for x in args.workflows.split(",") if x.strip()] if args.workflows else None
        summary = run_benchmark(
            PROJECT_ROOT,
            harnesses=harnesses,
            arms=arms,
            workflows=wfs,
            include_triggers=args.include_triggers,
            extra_workflow_cases=args.all_cases,
            repeats=args.repeats,
            concurrency=args.concurrency,
            timeout_sec=args.timeout,
            codex_effort=args.codex_effort,
            expose_skills_resources=not args.no_skill_resources,
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
