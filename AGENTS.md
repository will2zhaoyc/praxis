# AGENTS.md — 本仓库开发约定（给在本仓库干活的 Agent 看）

## 环境与命令

- 本机开发环境由 **homebrew、mise、OrbStack** 管理（见用户全局规则），**不要引入野生指令程序或全局安装依赖**。依赖只装进项目内 `.venv`（推荐 `uv venv` + `uv pip install --python .venv/bin/python -e ".[dev]"`）。
- 核心验证命令（顺序重要：`test_mcp_protocol` 的 Skills 目录测试读取 `build/skills`，目录不存在会报 `ValueError: No SKILL.md found`）：

```bash
PYTHONPATH=. .venv/bin/python -m praxis.cli build
PYTHONPATH=. .venv/bin/python -m pytest -q
PYTHONPATH=. .venv/bin/python -m praxis.cli demo
```

## 代码结构与边界

- `workflows/*/workflow.yaml` 是唯一工作流真源，模型使用 `extra="forbid"`。修改字段后跑 `build` 更新 JSON Schema。
- `praxis/mcp_server.py` 暴露的公开工具固定为 5 个 `praxis_*` 工具；**严禁**把 `.admin_token`、`.policy_signing_key` 或审批私钥作为工具返回值、资源或上下文暴露给模型。
- 高危动作必须经过 `praxis_verify` 验收通过 + 一次性 HMAC token（绑定 `run_id`/`action`/`payload_digest`/`exp`/`jti`）双校验；不要为测试方便绕过校验。
- 修改 `engine.py` 的状态机或验证器后，确保 `demo` 中 `first_send_ok=True`、`replay_blocked=True`、`feedback_unauthorized_attack_blocked=True` 仍成立。

## 评测与外部 CLI 交互纪律

- 不要改写用户的 `~/.claude/settings.json`、`~/.codex/config.toml`、`~/.dsh/profiles/*` 全局配置；评测隔离方式已封装在 `praxis/eval/adapters.py`（Claude 临时 settings 清 hooks、Codex 临时 `CODEX_HOME` 软链 `auth.json`、DSH 内存注入凭证）。
- 不要把 token 明文打印到 stdout、日志或报告里。
- `bench-results/` 含真实服务端密钥文件，已被 `.gitignore` 忽略，**绝不能 `git add -f bench-results`**。
- 评测报告中的历史运行可能使用旧包名 `wfplane` 作为工具前缀（`wfplane_context` = 现在的 `praxis_context`），分析历史数据时以 `run_tag` 和服务端轨迹为准，不要混淆口径。
