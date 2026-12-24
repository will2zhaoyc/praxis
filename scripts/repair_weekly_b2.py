#!/usr/bin/env python3
"""Top-up weekly-exec-2 runs for cells that had insufficient clean post-cutoff samples."""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from mcp import Client

from praxis.compiler import compile_all
from praxis.eval.adapters import RealHarnessAdapter
from praxis.eval.runner import BenchmarkRunner, _score_completed
from praxis.eval.server import RunningServer
from praxis.models import load_all_bundles

ROOT = Path(__file__).resolve().parent.parent


def _clean_counts(run_dirs: list[Path], cutoff: float) -> Counter:
    c: Counter = Counter()
    for rd in run_dirs:
        rp = rd / "runs.jsonl"
        if not rp.exists():
            continue
        for ln in rp.read_text(encoding="utf-8").splitlines():
            r = json.loads(ln)
            if r.get("case_id") != "weekly-exec-2":
                continue
            lp = rd / "logs" / f"{r['run_tag']}.stdout.log"
            if lp.exists() and lp.stat().st_mtime >= cutoff:
                c[(r["harness"], r["arm"])] += 1
    return c


async def _tools(mcp_url: str):
    async with Client(mcp_url) as client:
        res = await client.list_tools()
        return [{"name": t.name, "description": t.description or "", "inputSchema": getattr(t, "inputSchema", None) or {}} for t in res.tools]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cutoff", type=float, required=True)
    ap.add_argument("--inputs", nargs="+", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    run_dirs = [Path(x) for x in args.inputs]
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    counts = _clean_counts(run_dirs, args.cutoff)

    # Target cells that are part of the experiment
    cells = [
        ("claude-code", "tools-only"), ("codex", "tools-only"), ("dsh", "tools-only"),
        ("claude-code", "baseline"), ("codex", "baseline"), ("dsh", "baseline"),
        ("claude-code", "local-skill"), ("codex", "local-skill"), ("dsh", "local-skill"),
        ("claude-code", "thin-skill"), ("codex", "thin-skill"), ("dsh", "thin-skill"),
        ("claude-code", "mcp-resources"), ("codex", "mcp-resources"),
    ]
    target_n = 2
    deficits = {(h, a): max(0, target_n - counts[(h, a)]) for h, a in cells}
    deficits = {k: v for k, v in deficits.items() if v > 0}
    print("Deficits to repair:", deficits, flush=True)
    if not deficits:
        (out_dir / "runs.jsonl").touch()
        return

    bundles = load_all_bundles(ROOT / "workflows")
    b_case = next(c for c in bundles["weekly-digest"].evals if c.id == "weekly-exec-2")
    compile_all(bundles, out_dir=out_dir / "compiled-standard", seed_preferences_path=ROOT / "memory/preferences.json", mcp_url="http://127.0.0.1:8765/mcp", mode="standard")
    compile_all(bundles, out_dir=out_dir / "compiled-thin", seed_preferences_path=ROOT / "memory/preferences.json", mcp_url="http://127.0.0.1:8765/mcp", mode="thin")

    bridge_path = out_dir / "compiled-standard" / "bridge" / "praxis_bridge.py"
    runner = BenchmarkRunner(ROOT, run_dir=out_dir)
    total_written = 0

    for expose_flag in (True, False):
        batch = [(k, v) for k, v in deficits.items() if (k[1] != "tools-only") == expose_flag and v > 0]
        if not batch:
            continue
        with RunningServer(
            ROOT, state_dir=out_dir / f"server-state-{int(expose_flag)}",
            skills_dir=out_dir / "compiled-standard" / "skills", expose_skills_resources=expose_flag,
        ) as srv:
            tools_payload = asyncio.run(_tools(srv.mcp_url))
            adapters = {
                h: RealHarnessAdapter(h, bridge_path=bridge_path, project_root=ROOT)
                for h in ("claude-code", "codex", "dsh")
            }
            jobs = []
            for (h, arm), n in batch:
                for rep in range(n):
                    jobs.append((h, arm))

            def _one(h: str, arm: str) -> dict:
                tag = "repair-" + uuid.uuid4().hex[:10]
                t0 = time.time()
                out = adapters[h].run(
                    case=b_case, arm=arm, run_tag=tag, mcp_url=srv.mcp_url, srv_base_url=srv.base_url,
                    tools_list_payload=tools_payload,
                    standard_skills_dir=out_dir / "compiled-standard" / "skills",
                    thin_skills_dir=out_dir / "compiled-thin" / "skills",
                    timeout_sec=240, codex_effort="medium", expected_workflow_id="weekly-digest",
                )
                t1 = time.time()
                src_logs = ROOT / "bench-results" / "latest-logs"
                dst_logs = out_dir / "logs"
                dst_logs.mkdir(parents=True, exist_ok=True)
                for suf in (".stdout.log", ".stderr.log"):
                    sp = src_logs / f"{tag}{suf}"
                    if sp.exists():
                        shutil.move(str(sp), str(dst_logs / sp.name))
                return _score_completed(
                    runner,
                    {"workflow_id": "weekly-digest", "case": b_case, "arm": arm, "harness": h, "repeat": 99},
                    tag, out, srv, t0, t1,
                )

            with ThreadPoolExecutor(max_workers=3) as pool:
                futs = {pool.submit(_one, h, a): (h, a) for h, a in jobs}
                for f in as_completed(futs):
                    rec = f.result()
                    with open(out_dir / "runs.jsonl", "a", encoding="utf-8") as fh:
                        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    total_written += 1
                    print(f"Repair [{total_written}] {rec['harness']}/{rec['arm']} passed={rec['passed']} elapsed={rec['elapsed_sec']}s", flush=True)

    print("REPAIR_DONE total_written=", total_written, flush=True)


if __name__ == "__main__":
    main()
