"""In-process uvicorn server helper shared by tests, demos and live benchmarks."""

from __future__ import annotations

import asyncio
import socket
import tempfile
import threading
from pathlib import Path
from typing import Any

import uvicorn

from ..engine import WorkflowEngine
from ..mcp_server import create_mcp_server


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class RunningServer:
    def __init__(
        self,
        project_root: Path,
        *,
        state_dir: Path | None = None,
        skills_dir: Path | None = None,
        json_response: bool = True,
        stateless_http: bool = False,
        expose_skills_resources: bool = True,
    ):
        self.project_root = Path(project_root)
        self.state_dir = state_dir or Path(tempfile.mkdtemp(prefix="praxis-state-"))
        self.skills_dir = skills_dir or (self.project_root / "build" / "skills")
        self.json_response = json_response
        self.stateless_http = stateless_http
        self.expose_skills_resources = expose_skills_resources
        self.engine: WorkflowEngine | None = None
        self.port = free_port()
        self.mcp_url = f"http://127.0.0.1:{self.port}/mcp"
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "RunningServer":
        self.engine = WorkflowEngine(
            workflows_dir=self.project_root / "workflows",
            fixtures_dir=self.project_root / "fixtures",
            state_dir=self.state_dir,
            seed_preferences_path=self.project_root / "memory" / "preferences.json",
        )
        _, app = create_mcp_server(
            self.engine,
            self.skills_dir,
            json_response=self.json_response,
            stateless_http=self.stateless_http,
            expose_skills_resources=self.expose_skills_resources,
        )
        config = uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error")
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        for _ in range(100):
            if self._server.started:
                return self
            import time

            time.sleep(0.05)
        raise RuntimeError("praxis HTTP server failed to start within timeout")

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=5)
