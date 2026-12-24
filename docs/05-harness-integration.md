# 05 · 各 Harness 接入指南与自定义工作流指南

本文所有配置与坑点都来自本机对 Claude Code 2.1.339、Codex CLI 0.180、DSH 0.3.0-rc.5 的**真实隔离运行验证**（代码见 `praxis/eval/adapters.py`）。

---

## 1. 服务端启动与三种接入通道

先编译一次并启动常驻服务端：

```bash
PYTHONPATH=. .venv/bin/python -m praxis.cli build
PYTHONPATH=. .venv/bin/python -m praxis.cli serve --transport streamable-http --host 127.0.0.1 --port 8765
```

启动后，服务端同时提供三类入口（状态与密钥目录默认在 `.praxis/server`，可用环境变量 `PRAXIS_STATE_DIR` 覆盖）：

| 通道 | 地址 / 方式 | 适合谁 |
|---|---|---|
| **MCP Streamable HTTP** | `http://127.0.0.1:8765/mcp`（工具 5 个 + `skill://` 资源 + SEP-2640 Skills 扩展） | Claude Code、Codex、Cursor、自建 `mcp` SDK 客户端 |
| **MCP stdio** | `praxis serve --transport stdio` | 偏好本地子进程方式挂载 MCP 的宿主 |
| **纯 HTTP 工具桥** | `POST http://127.0.0.1:8765/api/tools/<tool_name>`，JSON body 直接是工具参数 | 没有 MCP 工具客户端插件的宿主（如 DSH headless），配合 `praxis_bridge.py` 使用 |

给服务端的每次 HTTP/MCP 请求建议带上 `X-Run-Tag: <你的自定义追踪ID>`，服务端会把它记为 run 的 `client_tag`，方便审计和评测归因。

> **桥接器用法**（`build/bridge/praxis_bridge.py` 或各技能目录下 `scripts/praxis_bridge.py`）：纯 Python 标准库实现，不需要在目标环境装 `mcp` 包。
>
> ```bash
> export PRAXIS_URL="http://127.0.0.1:8765"   # 末尾带不带 /mcp 都可以
> export PRAXIS_RUN_TAG="my-trace-001"        # 可选
> python3 praxis_bridge.py praxis_search_workflows '{}'
> python3 praxis_bridge.py praxis_context '{"workflow_id":"weekly-digest","inputs":{"source_ref":"batch_1"}}'
> # 或用子命令形式调用任意工具：
> python3 praxis_bridge.py call praxis_step '{"run_id":"run_xxx","step_id":"collect"}'
> ```

---

## 2. Claude Code 接入

### 2.1 项目级接入（最推荐日常用）

把编译产物里的两样东西放到你的项目根目录：

```text
<你的项目>/.mcp.json                         # 来自 build/harnesses/claude-project/.mcp.json
<你的项目>/.claude/skills/<workflow>/        # 来自 build/harnesses/claude-project/.claude/skills/
```

`build/harnesses/claude-project/.mcp.json` 内容：

```json
{"mcpServers": {"praxis": {"type": "http", "url": "http://127.0.0.1:8765/mcp"}}}
```

或者使用 `build/plugins/claude-code/` 作为 Claude 原生插件安装（包含 `.claude-plugin/plugin.json`、`.mcp.json` 和 `skills/`）。

### 2.2 实测验证出的三个要点（踩坑实录）

1. **`--permission-mode dontAsk` 在非交互模式下会拒绝 MCP 和 Python Bash**：
   如果无人值守跑 Claude Code 时用了 `dontAsk`，MCP 调用和 `python3 ...` 会因权限被拒导致模型直接放弃执行。可靠配方是：
   - `--permission-mode default` + 精确 `--allowedTools` 白名单，例如：
     `mcp__praxis mcp__praxis__* Skill Read Glob Grep ToolSearch ListMcpResourcesTool ReadMcpResourceTool "Bash(python3:*)"`
2. **用临时 settings 隔离全局 hooks，而不是改用户全局文件**：
   如果用户 `~/.claude/settings.json` 里有 `SessionStart`/`PreToolUse` hooks 或第三方插件，自动化评测/批处理可能受到干扰。Praxis 评测适配器做法是写一个临时 `chmod 0600` 的 settings 文件（只复制原配置中的 `env` 块并设 `"hooks": {}`），再传：
   `--setting-sources project --settings <临时settings.json> --strict-mcp-config --mcp-config <临时mcp.json>`，stdin 设为 `DEVNULL`。
3. **Skills over MCP 的双轨现实**：
   - 在 Anthropic 官方网关且开关打开时，Claude Code 可使用 SEP-2640 Skills 扩展；
   - 在非 Anthropic 兼容网关（例如本机 DeepSeek Anthropic 网关）下，实测 Claude Code 2.1.339 **不会自动调 `skills/list`**，而是靠模型 `ToolSearch` 找 `ReadMcpResourceTool` 读 `skill://<workflow>/SKILL.md`。因此保留本地 `.claude/skills`（触发最稳）或服务端 `skill://` 资源双轨很有必要。

---

## 3. Codex CLI 接入

### 3.1 项目级接入

使用 `build/harnesses/codex-project/` 中的内容：
- `.agents/skills/<workflow>/SKILL.md`：Codex 原生技能发现目录，Codex 会自己读 `SKILL.md`；
- `.codex-plugin/plugin.json` 与 `.mcp.json`：MCP 配置 `{"mcpServers":{"praxis":{"type":"http","url":"http://127.0.0.1:8765/mcp"}}}`；
- `AGENTS.md`：说明何时优先用 Praxis 工作流。

### 3.2 无人值守 headless 实测要点

Codex 0.180 在 `approval_policy = "never"` 下，**MCP 工具默认仍会报 `MCP tool call requires approval`**！必须在 `config.toml` 的 MCP server 段显式设置 `default_tools_approval_mode = "approve"`。

可用的隔离 `CODEX_HOME/config.toml` 模板（评测适配器正是这样写的，不影响用户 `~/.codex/config.toml`）：

```toml
model = "gpt-6-luna"
model_reasoning_effort = "medium"
approval_policy = "never"
sandbox_mode = "workspace-write"
web_search = "disabled"

[mcp_servers.praxis]
url = "http://127.0.0.1:8765/mcp"
default_tools_approval_mode = "approve"
startup_timeout_sec = 20
tool_timeout_sec = 120
http_headers = { "X-Run-Tag" = "my-codex-run" }
```

运行参数：`codex exec --json --ephemeral --skip-git-repo-check --ignore-rules --no-read-memories -C <工作目录> "<prompt>"`，并设置 `CODEX_HOME` 指向含软链 `auth.json`（指向真实 `~/.codex/auth.json`）和上述 `config.toml` 的临时目录。

注意两个坑：
- **不要加 `--ignore-user-config`**——它会把临时 `CODEX_HOME` 里的 `config.toml` 也一起忽略掉；
- `default_tools_approval_mode` 不设 `"approve"` 时 MCP 工具无法执行。

---

## 4. DeepSeek Harness（DSH）接入

### 4.1 本地技能原生发现 + 桥接工具调用

DSH headless 0.3.0 原生支持从项目 `.agents/skills/<name>/SKILL.md` 发现技能，并且有内置 `skill` 工具（模型调用事件形如 `{"type":"tool_call","tool":"skill","input":{"name":"..."}}`）。因此：

1. 把 `build/harnesses/dsh-project/.agents/skills/` 拷入目标工作区；
2. 把 `build/bridge/praxis_bridge.py` 放到目标工作区根目录；
3. 在 `AGENTS.md` 中写明工具参数 Schema 说明（**只写工具签名，不重复写 SOP 细节**，避免双份维护）和调用方式：
   `python3 praxis_bridge.py <tool_name> '<json_args>'`。
   如需传自定义环境变量，设置 `PRAXIS_URL` 和 `PRAXIS_RUN_TAG`。

> 注：DSH headless 默认 bundle 没有通用 MCP 工具客户端插件，所以走桥接脚本是当前最稳定的接法。凭证方面，DSH 使用 `deepseek-official` 提供商时需要环境变量 `DEEPSEEK_API_KEY` 存在；评测中是从本机已有配置在内存读取注入子进程 env，不落盘。

---

## 5. Cursor 与自建 Agent（Python / TS SDK）

### Cursor
把 `build/harnesses/cursor-project/` 下的 `.cursor/skills/`、`.cursor/rules/praxis.mdc` 和 `.cursor/mcp.json` 放入项目根目录。规则文件 `alwaysApply: false` 避免无差别注入上下文，只在匹配工作流时提示读取技能并调用 `praxis` MCP。

### 自建 Agent（官方 MCP Python SDK v2）
支持官方 SEP-2640 Skills 扩展的客户端代码（以下写法与 `tests/test_mcp_protocol.py` 完全一致，已在 `mcp==2.4.1` 上实测通过，含客户端侧 sha256 校验）：

```python
import asyncio
from mcp import Client
from mcp.extensions.skills.client import SkillsClientExtension

async def main():
    async with Client("http://127.0.0.1:8765/mcp", extensions=[SkillsClientExtension()]) as client:
        tools = await client.list_tools()                       # 5 个 praxis_* 工具
        ext = client.extension(SkillsClientExtension)
        sk = await ext.list_skills()                            # skills/list
        one = sk.skills[0]
        await ext.get_skill(one.uri)                            # skills/get
        f = await ext.read_file(one, "SKILL.md")                 # 自动校验 sha256 摘要
        ctx = await client.call_tool(
            "praxis_context",
            {"workflow_id": one.frontmatter["name"], "inputs": {"report_ref": "sales_2"}},
        )
        print(client.protocol_version, ctx.structured_content["run_id"])

asyncio.run(main())
```

建议所有自建 Agent 遵循同一个最小循环：
`praxis_context`（拿实时 rules/lessons/run_id）→ 按返回 `next_step` 执行 `praxis_step` 和模型生成 → `praxis_verify` 验收（不通过就按失败项修改重提）→ 若需外发则请求人类运行 `praxis approve` 拿一次性 token。

---

## 6. 接入你自己的真实工作流（替换演示内容）

当前 `workflows/` 下内置了三个演示工作流，用来证明机制可跑通。换成你自己的 SOP 只需要四步：

1. **写真源**：在 `workflows/<your-id>/workflow.yaml` 定义 `id`、`name`、`description`、`trigger_phrases`、`input_schema`（`properties` / `required` / `additionalProperties: false`）、`preference_refs`、`steps`（每步 `id`、`title`、`kind` / `instruction`）、验收规则 `verification` 和可选 `side_effects`（如受控 `send-external`）。字段说明见 `workflows/schema/workflow.schema.json`（`extra="forbid"`，写错字段名会立刻报错）。
2. **接真实数据源与确定性函数**：`collect` / `dedup` / `compute` 对应 `praxis/engine.py` 中的处理函数——把演示里读 `fixtures/` 的逻辑换成读你的飞书文档/多维表格、Notion、GitHub Issues 或内部 API，返回结构化结果给模型起草。
3. **写验证器与评测集**：在 `praxis/engine.py` 的领域验证器部分添加你业务专属的检查（必含锚点、禁词、合规字段），并在 `workflows/<your-id>/evals.yaml` 写好正例执行用例、触发正例与负例探针。
4. **编译分发**：`praxis build` 后用 `pytest -q` 跑回归，再重启 `praxis serve` 即可让各端生效（`thin` 技能和实时 `preferences`/`lessons` 甚至不需要重发本地文件）。
