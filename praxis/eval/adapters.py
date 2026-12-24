"""Harness adapters driving real local agent CLIs in isolated workspaces, plus a mock harness."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..models import EvalCase


def _resolve_bin(env_key: str, candidates: list[str], name_on_path: str) -> Path:
    if os.environ.get(env_key):
        return Path(os.environ[env_key]).expanduser()
    found = shutil.which(name_on_path)
    if found:
        return Path(found)
    for c in candidates:
        p = Path(c).expanduser()
        if p.exists():
            return p
    return Path(name_on_path)


CLAUDE_BIN = _resolve_bin("PRAXIS_CLAUDE_BIN", ["~/.local/bin/claude", "/opt/homebrew/bin/claude", "/usr/local/bin/claude"], "claude")
CODEX_BIN = _resolve_bin(
    "PRAXIS_CODEX_BIN",
    ["/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex", "~/.local/bin/codex", "/opt/homebrew/bin/codex"],
    "codex",
)
DSH_BIN = _resolve_bin("PRAXIS_DSH_BIN", ["~/.local/bin/dsh", "/opt/homebrew/bin/dsh"], "dsh")


@dataclass
class HarnessRunOutput:
    harness: str
    arm: str
    exit_code: int
    timed_out: bool
    elapsed_sec: float
    model: str = ""
    final_text: str = ""
    native_tool_calls: list[dict[str, Any]] = field(default_factory=list)
    native_skill_event: bool = False
    native_skill_names: list[str] = field(default_factory=list)
    available_skills: list[str] = field(default_factory=list)
    workspace_path: str = ""
    error: str = ""
    raw_events: list[dict[str, Any]] = field(default_factory=list)


def _safe_env() -> dict[str, str]:
    env = dict(os.environ)
    # Avoid Electron run-as-node child-process conflicts and unrelated tool overrides
    env.pop("ELECTRON_RUN_AS_NODE", None)
    return env


def _claude_isolated_settings_file(tmp_dir: Path) -> Path:
    user_settings_path = Path.home() / ".claude" / "settings.json"
    env_block: dict[str, str] = {}
    if user_settings_path.exists():
        data = json.loads(user_settings_path.read_text(encoding="utf-8"))
        env_block = {k: str(v) for k, v in (data.get("env") or {}).items()}
    st_path = tmp_dir / "claude-settings.json"
    st_path.write_text(json.dumps({"env": env_block, "hooks": {}}, ensure_ascii=False), encoding="utf-8")
    os.chmod(st_path, 0o600)
    return st_path


def render_dsh_tool_instructions(tool_specs: list[dict[str, Any]], bridge_path: Path) -> str:
    """Equivalent of MCP tools/list for DSH, whose headless bundle exposes no MCP tool plugin."""
    lines = [
        "# 可用工作流工具（通过命令行桥接调用）",
        "",
        "当前环境通过本地工作流服务桥接提供以下工具。调用格式：",
        f'`python3 "{bridge_path}" <tool_name> \'<json_args>\'`',
        "",
        "桥接服务地址已在环境变量 PRAXIS_URL 中配置。工具返回的是 JSON 字符串。",
        "不要尝试直接读取服务端运行状态文件或密钥文件。",
        "",
    ]
    for t in tool_specs:
        lines.append(f"## {t['name']}")
        lines.append(str(t.get("description") or "").strip())
        schema = t.get("inputSchema") or t.get("input_schema") or {}
        lines.append("参数 JSON Schema：")
        lines.append("```json")
        lines.append(json.dumps(schema, ensure_ascii=False, indent=2))
        lines.append("```")
        lines.append("")
    return "\n".join(lines)


def _place_skills(
    workspace: Path,
    arm: str,
    harness: str,
    skills_source_dir: Path,
    workflow_ids: list[str] | None = None,
) -> None:
    if arm not in ("local-skill", "thin-skill"):
        return
    ids = workflow_ids or sorted(p.name for p in skills_source_dir.iterdir() if (p / "SKILL.md").exists())
    rel_root = Path(".claude/skills") if harness == "claude-code" else Path(".agents/skills")
    for wid in ids:
        src = skills_source_dir / wid
        dst = workspace / rel_root / wid
        shutil.copytree(src, dst)


class RealHarnessAdapter:
    def __init__(self, name: str, bridge_path: Path, project_root: Path):
        self.name = name
        self.bridge_path = Path(bridge_path)
        self.project_root = Path(project_root)

    def available(self) -> tuple[bool, str]:
        if self.name == "claude-code":
            return (CLAUDE_BIN.exists(), str(CLAUDE_BIN))
        if self.name == "codex":
            return (CODEX_BIN.exists(), str(CODEX_BIN))
        if self.name == "dsh":
            return (DSH_BIN.exists(), str(DSH_BIN))
        return (False, "unknown harness")

    def run(
        self,
        *,
        case: EvalCase,
        arm: str,
        run_tag: str,
        mcp_url: str,
        srv_base_url: str,
        tools_list_payload: list[dict[str, Any]],
        standard_skills_dir: Path,
        thin_skills_dir: Path,
        timeout_sec: int = 240,
        codex_effort: str = "medium",
        expected_workflow_id: str | None = None,
    ) -> HarnessRunOutput:
        workspace = Path(tempfile.mkdtemp(prefix=f"wfbench-{self.name}-{arm}-"))
        home_tmp = Path(tempfile.mkdtemp(prefix=f"wfbench-home-{self.name}-"))
        env = _safe_env()
        env["PRAXIS_URL"] = srv_base_url
        env["PRAXIS_RUN_TAG"] = run_tag
        keep_workspace = os.environ.get("PRAXIS_KEEP_WORKSPACE") == "1"

        skills_dir = standard_skills_dir if arm == "local-skill" else thin_skills_dir
        # Only place the relevant workflow skill for local-skill/thin-skill execute cases (realistic scoped install)
        wf_filter: list[str] | None = None
        if case.kind == "execute":
            wid = expected_workflow_id or case.inputs.get("workflow_id")
            if wid and isinstance(wid, str):
                wf_filter = [wid]
        _place_skills(workspace, arm, self.name, skills_dir, wf_filter)

        prompt = case.prompt
        cmd: list[str] = []
        cfg_files: list[Path] = []

        try:
            if self.name == "claude-code":
                settings_path = _claude_isolated_settings_file(home_tmp)
                mcp_cfg = {
                    "mcpServers": {
                        "praxis": {
                            "type": "http",
                            "url": mcp_url,
                            "headers": {"X-Run-Tag": run_tag},
                        }
                    }
                }
                mcp_cfg_path = home_tmp / "mcp-config.json"
                mcp_cfg_path.write_text(json.dumps(mcp_cfg), encoding="utf-8")
                if arm == "mcp-resources":
                    prompt += "\n（提示：已连接的 MCP 服务可能通过 skill:// 资源提供工作流说明和参考资料，可按需查看。）"
                cmd = [
                    str(CLAUDE_BIN),
                    "-p",
                    prompt,
                    "--output-format",
                    "stream-json",
                    "--verbose",
                    "--setting-sources",
                    "project",
                    "--settings",
                    str(settings_path),
                    "--strict-mcp-config",
                    "--mcp-config",
                    str(mcp_cfg_path),
                    "--permission-mode",
                    "default",
                    "--allowedTools",
                    "mcp__praxis",
                    "mcp__praxis__*",
                    "Skill",
                    "Read",
                    "Glob",
                    "Grep",
                    "ToolSearch",
                    "ListMcpResourcesTool",
                    "ReadMcpResourceTool",
                    "Bash(python3:*)",
                    "Bash(python:*)",
                    "Bash(cat:*)",
                    "Bash(ls:*)",
                    "Bash(python3*praxis_bridge.py*)",
                ]

            elif self.name == "codex":
                codex_home = home_tmp / "codex-home"
                codex_home.mkdir(parents=True)
                os.symlink(Path.home() / ".codex" / "auth.json", codex_home / "auth.json")
                cfg = (
                    'model = "gpt-6-luna"\n'
                    f'model_reasoning_effort = "{codex_effort}"\n'
                    'approval_policy = "never"\n'
                    'sandbox_mode = "workspace-write"\n'
                    'web_search = "disabled"\n\n'
                    "[mcp_servers.praxis]\n"
                    f'url = "{mcp_url}"\n'
                    'default_tools_approval_mode = "approve"\n'
                    "startup_timeout_sec = 20\n"
                    "tool_timeout_sec = 120\n"
                    f'http_headers = {{ "X-Run-Tag" = "{run_tag}" }}\n'
                )
                (codex_home / "config.toml").write_text(cfg, encoding="utf-8")
                env["CODEX_HOME"] = str(codex_home)
                if arm == "mcp-resources":
                    prompt += "\n（提示：已连接的 MCP 服务可能通过 skill:// 资源提供工作流说明和参考资料，可按需查看。）"
                cmd = [
                    str(CODEX_BIN),
                    "exec",
                    "--json",
                    "--ephemeral",
                    "--skip-git-repo-check",
                    "--ignore-rules",
                    "--no-read-memories",
                    "-C",
                    str(workspace),
                    prompt,
                ]

            elif self.name == "dsh":
                # Copy bridge script into the isolated workspace so agent never needs project-root paths
                local_bridge = workspace / "praxis_bridge.py"
                shutil.copy2(self.bridge_path, local_bridge)
                (workspace / "AGENTS.md").write_text(
                    render_dsh_tool_instructions(tools_list_payload, Path("praxis_bridge.py")), encoding="utf-8"
                )
                # Inject DeepSeek API key in-memory only from existing user Claude env block (never written or logged)
                try:
                    st = json.loads((Path.home() / ".claude" / "settings.json").read_text(encoding="utf-8"))
                    key_val = (st.get("env") or {}).get("ANTHROPIC_AUTH_TOKEN", "")
                    if key_val and "DEEPSEEK_API_KEY" not in env:
                        env["DEEPSEEK_API_KEY"] = key_val
                except Exception:
                    pass
                if arm == "mcp-resources":
                    prompt += f"\n（提示：也可以通过桥接脚本读取服务或查阅工作流工具返回的资料。）"
                cmd = [
                    str(DSH_BIN),
                    "headless",
                    "--json",
                    "--permission-mode",
                    "workspace-write",
                    "--approval-policy",
                    "never",
                    prompt,
                ]

            t0 = time.time()
            proc = subprocess.Popen(
                cmd,
                cwd=str(workspace),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            timed_out = False
            try:
                stdout, stderr = proc.communicate(timeout=timeout_sec)
            except subprocess.TimeoutExpired:
                timed_out = True
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except Exception:
                    proc.kill()
                stdout, stderr = proc.communicate(timeout=10)
            elapsed = time.time() - t0
            out = self._parse(self.name, arm, proc.returncode or -1, timed_out, elapsed, stdout or "", stderr or "")
            if self.name == "codex" and not out.model:
                out.model = f"gpt-6-luna (effort={codex_effort}, config)"
            if self.name == "dsh" and not out.model:
                out.model = "deepseek-flash (deepseek-official, config)"
            out.workspace_path = str(workspace)
            out.raw_events = []  # not persisted in full inside memory JSON to keep results compact

            # Persist per-case raw logs for auditability
            log_dir = self.project_root / "bench-results" / "latest-logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            (log_dir / f"{run_tag}.stdout.log").write_text(stdout or "", encoding="utf-8")
            (log_dir / f"{run_tag}.stderr.log").write_text(stderr or "", encoding="utf-8")
            return out
        finally:
            if not keep_workspace:
                shutil.rmtree(workspace, ignore_errors=True)
            shutil.rmtree(home_tmp, ignore_errors=True)

    @staticmethod
    def _parse(
        harness: str, arm: str, exit_code: int, timed_out: bool, elapsed: float, stdout: str, stderr: str
    ) -> HarnessRunOutput:
        tool_calls: list[dict[str, Any]] = []
        skill_event = False
        skill_names: list[str] = []
        available_skills: list[str] = []
        model = ""
        final_text = ""
        seen_ids: set[str] = set()

        for line in stdout.splitlines():
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if harness == "claude-code":
                if d.get("type") == "system" and d.get("subtype") == "init":
                    model = str(d.get("model") or model)
                    sk = d.get("skills") or []
                    if isinstance(sk, list):
                        available_skills = [str(x.get("name") if isinstance(x, dict) else x) for x in sk]
                    elif isinstance(sk, dict):
                        available_skills = [str(k) for k in sk.keys()]
                if d.get("type") == "assistant":
                    for c in (d.get("message", {}).get("content") or []):
                        if isinstance(c, dict) and c.get("type") == "tool_use":
                            name = str(c.get("name", ""))
                            inp = c.get("input") or {}
                            if c.get("id") not in seen_ids:
                                seen_ids.add(c.get("id"))
                                tool_calls.append({"name": name, "input": inp})
                            if name == "Skill":
                                sk_name = str(inp.get("skill") or inp.get("name") or "")
                                skill_names.append(sk_name)
                                if sk_name:
                                    skill_event = True
                if d.get("type") == "result":
                    final_text = str(d.get("result") or "")
                    model = str(d.get("model") or model)
            elif harness == "codex":
                if d.get("type") == "item.completed":
                    it = d.get("item") or {}
                    t = it.get("type")
                    iid = it.get("id")
                    if iid in seen_ids:
                        continue
                    seen_ids.add(iid)
                    if t == "mcp_tool_call":
                        tool_calls.append({"name": f"mcp__{it.get('server')}__{it.get('tool')}", "input": it.get("arguments") or {}})
                    elif t == "command_execution":
                        cmd_s = str(it.get("command") or "")
                        tool_calls.append({"name": "Bash", "input": {"command": cmd_s}})
                        if "SKILL.md" in cmd_s:
                            skill_event = True
                            for part in (".agents/skills/", ".claude/skills/"):
                                if part in cmd_s:
                                    seg = cmd_s.split(part, 1)[1]
                                    skn = seg.split("/", 1)[0]
                                    if skn:
                                        skill_names.append(skn)
                    elif t == "agent_message":
                        txt = str(it.get("text") or "")
                        if it.get("phase") != "commentary":
                            final_text = txt
                        elif not final_text:
                            final_text = txt
            elif harness == "dsh":
                call_ids: set[str] = set()
                for line in stdout.splitlines():
                    line = line.strip()
                    if not line.startswith("{"):
                        continue
                    try:
                        d = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if d.get("type") == "text":
                        final_text = str(d.get("text") or final_text)
                    if d.get("type") == "final" and d.get("text"):
                        final_text = str(d.get("text"))
                    if d.get("type") == "tool_call":
                        cid = str(d.get("callId") or "")
                        if cid and cid in call_ids:
                            continue
                        call_ids.add(cid)
                        tname = str(d.get("tool") or d.get("name") or "")
                        inp = d.get("input") or d.get("arguments") or {}
                        tool_calls.append({"name": tname, "input": inp})
                        if tname == "skill":
                            skn = str(inp.get("name") or inp.get("skill") or "")
                            skill_names.append(skn)
                            skill_event = True
                        cmd_s = str(inp.get("command") or "") if isinstance(inp, dict) else ""
                        fp_s = str(inp.get("file_path") or "") if isinstance(inp, dict) else ""
                        for s in (cmd_s, fp_s):
                            if ".agents/skills/" in s and "SKILL.md" in s:
                                seg = s.split(".agents/skills/", 1)[1]
                                skn = seg.split("/", 1)[0]
                                if skn:
                                    skill_names.append(skn)
                                    skill_event = True
                return HarnessRunOutput(
                    harness=harness,
                    arm=arm,
                    exit_code=exit_code,
                    timed_out=timed_out,
                    elapsed_sec=round(elapsed, 2),
                    model=model,
                    final_text=final_text,
                    native_tool_calls=tool_calls,
                    native_skill_event=skill_event,
                    native_skill_names=sorted(set(skill_names)),
                    available_skills=available_skills,
                )

        return HarnessRunOutput(
            harness=harness,
            arm=arm,
            exit_code=exit_code,
            timed_out=timed_out,
            elapsed_sec=round(elapsed, 2),
            model=model,
            final_text=final_text,
            native_tool_calls=tool_calls,
            native_skill_event=skill_event,
            native_skill_names=sorted(set(skill_names)),
            available_skills=available_skills,
        )
