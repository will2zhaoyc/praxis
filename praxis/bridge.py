#!/usr/bin/env python3
"""Stdlib-only standalone bridge to the praxis workflow service.

Works with the system Python (no third-party packages required) so non-MCP harnesses
can call the exact same server-side policy/verification gateway.

Usage:
  python3 praxis_bridge.py praxis_context '{"workflow_id":"weekly-digest","inputs":{"source_ref":"batch_1"}}'
  python3 praxis_bridge.py call praxis_step '{"run_id":"run_...","step_id":"collect"}'
  echo '{"workflow_id":"weekly-digest"}' | python3 praxis_bridge.py praxis_search_workflows -

Environment:
  PRAXIS_URL       Server base URL (default http://127.0.0.1:8765; trailing /mcp allowed)
  PRAXIS_RUN_TAG   Optional trace attribution tag sent as X-Run-Tag header
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any


DEFAULT_URL = "http://127.0.0.1:8765"


def base_url() -> str:
    url = os.environ.get("PRAXIS_URL", DEFAULT_URL).rstrip("/")
    if url.endswith("/mcp"):
        url = url[: -len("/mcp")]
    return url


def call_tool(tool_name: str, args: dict[str, Any], timeout: float = 120.0) -> dict[str, Any]:
    body = json.dumps(args, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    tag = os.environ.get("PRAXIS_RUN_TAG", "")
    if tag:
        headers["X-Run-Tag"] = tag
    req = urllib.request.Request(f"{base_url()}/api/tools/{tool_name}", data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {"ok": False, "error": f"HTTP {exc.code}: {raw[:500]}"}
    except Exception as exc:
        return {"ok": False, "error": f"bridge request failed: {exc}"}


def main(argv: list[str]) -> int:
    args = list(argv[1:])
    if args and args[0] == "call":
        args = args[1:]
    if not args or args[0] in ("-h", "--help"):
        print(__doc__)
        return 0 if args else 2
    tool_name = args[0]
    if len(args) >= 2 and args[1] != "-":
        payload = json.loads(args[1])
    else:
        payload = json.loads(sys.stdin.read() or "{}")
    result = call_tool(tool_name, payload)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
