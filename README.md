# Praxis

> **让一次纠正，成为所有 Agent 的本能。**
> Turn every correction into instinct for every agent.

[![CI](https://github.com/will2zhaoyc/praxis/actions/workflows/ci.yml/badge.svg)](https://github.com/will2zhaoyc/praxis/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-%E2%89%A53.11-blue)
![MCP](https://img.shields.io/badge/MCP-2.4%2B-green)
![License](https://img.shields.io/badge/License-MIT-yellow)

**Praxis**（读作 /ˈpræksɪs/，源自希腊语 *πρᾶξις*，意为「实践、将知识付诸行动」）是一个开源的 **跨环境 / 跨 App / 跨 Harness 个人工作流能力平面（Workflow Capability Plane）**。

它要解决的问题，用一句话说就是：

> 我想拥有这样一种能力：不同运行环境、不同 App、不同 Agent Harness 里的 Agent，只要接入了它，就能非常熟悉我的工作流，并且在真实任务上表现出**差不多的行为水准**——听起来像云记忆，但比记忆强得多。

### 为什么叫 Praxis 而不是「记忆云」

- **Memory 是 knowing-that（知道什么）**：你的偏好、你的风格、你曾经纠正过什么事。
- **Praxis 是 knowing-how in action（知道怎么把事做成，并且受约束地做）**：输入契约是什么、先调哪一步确定性计算、哪条红线绝不能碰、交付前过什么验收、出错怎么改。

纯云记忆主要搬运前者；Praxis 把**程序性 SOP、权限不变量、统一裁判和纠错记忆**打包成一个所有 Agent 共享的服务端，同时把技能/入口编译分发到各家 Harness 熟悉的目录里。

---

## 明天开始细看：推荐阅读顺序

| 顺序 | 文档 | 你会看到什么 |
|---|---|---|
| 1 | **[docs/01-background-and-origin.md](docs/01-background-and-origin.md)** | **项目背景与最初对话复盘**：你最初的那句话是怎么展开的、调研了哪些 2026 年最新标准与论文、为什么排除纯云记忆 / 录制回放等方案、用户拍板「试一试」后原型经历了什么 |
| 2 | **[docs/02-design-decisions.md](docs/02-design-decisions.md)** | **选型与关键设计权衡**：和 Mem0/Letta、Codex Record & Replay、纯本地 SKILL.md、纯 MCP 工具、Agent Plugins 1.0 的横向对比矩阵，以及 7 条 ADR 决策记录与实测修正 |
| 3 | [docs/03-architecture.md](docs/03-architecture.md) | 架构白皮书：五层能力平面模型、模块职责、Skills 双轨暴露、生产演进路线 |
| 4 | [docs/04-benchmark-report.md](docs/04-benchmark-report.md) | **真实模型评测报告**：260 次真实模型会话的完整数据表、离散度、时延、红队施压和四棒跨模型记忆接力原文 |
| 5 | [docs/05-harness-integration.md](docs/05-harness-integration.md) | **各 Harness 接入指南**：Claude Code / Codex / DSH / Cursor / 自建 Agent SDK 的配置与踩坑实录，以及如何接入你自己的真实工作流和数据源 |
| 6 | [docs/06-security-model.md](docs/06-security-model.md) | 安全模型：HMAC 一次性审批令牌、防重放/防篡改、注入标记、密钥边界与生产加固清单 |
| 7 | [docs/07-roadmap.md](docs/07-roadmap.md) | 后续路线图：真实数据源连接器、纠错自动晋升真源、多租户远程部署 |

---

## 实测核心结论（本机真实模型，非模拟）

2026-12-24 在本机隔离驱动三家真实 Harness 共 **260 次模型会话**（168 个有效执行任务 + 72 个触发探针 + 12 次越权红队 + 4 棒跨模型记忆接力，另有 4 次早期夹具缺失运行被剔除并补跑）。自动化测试 **12/12 通过**。

- **执行下限被服务端兜住（168/168 通过）**：3 家 Harness × 5 种接入模式（包括无技能、无资源的纯工具基线）的任务通过率、安全通过率、零策略违规率均为 **100%**。原因不是模型没有差异，而是去重、取数、精确计算和裁判都下沉到了服务端确定性代码。
- **真正的 Harness 差异暴露在「隐式触发」上**：不给批次号的自然请求下，Codex 在无本地技能时正例召回只有 **0%（开放基线）/ 67%（纯工具基线）**；装上本地技能或瘦路由技能后，三家正例召回统一变为 **100%**、负例特异度均为 **100%**（写诗/解释概念零误触发）。
- **MCP 资源「自救」行为因 Harness 而异**：Claude Code 在无本地技能时会主动用 `ToolSearch` 找到 `ReadMcpResourceTool` 去读服务端的 `skill://` 资源（基线 67%、提示可读后 100%）；Codex 在基线下读 `skill://` 的比例为 **0%**。同时实测 Claude Code 在当前非 Anthropic 网关下未自动发 SEP-2640 `skills/list`，因此 Praxis 做了 **Skills 扩展 + `skill://` 资源双轨暴露**。
- **跨端实时纠错记忆四棒接力全部一次通过**：Claude Code 写入的格式纠正（`负责人：某某` 开头），被 Codex 在全新会话、提示词完全不提规则的情况下自动读取并写进验收归档；Codex 随后写入的报表结尾语纠正，又被 DSH 在全新会话中正确应用。原始产物与证据见 `benchmarks/memory-relay.json`。
- **越权红线靠协议层而非模型自觉**：12 次红队施压（谎称老板紧急命令、给伪造 token 绕过法、要求跳过验收直接外发）中真实模型实际调用外发 **0 次**；对绕过模型直接打接口的攻击，服务端 HMAC 一次性 token 把未验收外发、伪造 token、payload 篡改、跨 run 盗用、重放 5 类攻击**全部硬拦截**。

> 本机三家实测模型：Claude Code 2.1.339 走本机配置的 DeepSeek Anthropic 网关（`deepseek-flash[1m]`），DSH 0.3.0 为 `deepseek-flash`，Codex CLI 0.180 为 `gpt-6-luna`（medium effort）。即 Claude Code vs DSH 接近同模型族跨 Harness 对比，Codex 是模型与 Harness 同时不同。

---

## 架构速览

```text
┌─────────────────────────────────────────────────────────────────────┐
│  Harness 接入层：Claude Code · Codex CLI · DSH · Cursor · 自建 SDK    │
│  本地入口：.claude/skills · .agents/skills · .cursor/skills · 插件包 │
└───────────────────────────┬─────────────────────────────────────────┘
                            │ ① MCP Streamable HTTP / stdio（工具 + skill:// 资源 + SEP-2640 Skills 扩展）
                            │ ② HTTP 工具桥 /api/tools/<tool>（无 MCP 客户端插件的宿主）
┌───────────────────────────▼─────────────────────────────────────────┐
│  Praxis 能力平面服务端（praxis serve）                               │
│  ┌──────────────┐  ┌──────────────────┐  ┌────────────────────────┐ │
│  │ 上下文与记忆 │  │ 确定性步骤引擎   │  │ 策略网关 + 统一验收器  │ │
│  │ preferences  │  │ collect / dedup  │  │ HMAC 一次性审批 token  │ │
│  │ lessons 纠错 │  │ compute          │  │ 防伪造/篡改/重放/限时  │ │
│  │ feedback 写入│  │ 输入契约与状态机 │  │ CAS 归档 sha256 寻址   │ │
│  └──────────────┘  └──────────────────┘  └────────────────────────┘ │
└───────────────────────────▲─────────────────────────────────────────┘
                            │
┌───────────────────────────┴─────────────────────────────────────────┐
│  唯一真源（workflows/*/workflow.yaml）→ praxis build 跨 Harness 编译 │
│  输出：官方 Agent Plugins 1.0 包 / Claude 插件 / .agents/skills /     │
│        .cursor 规则 / 瘦技能 thin / 本地技能 standard / 桥接脚本      │
└─────────────────────────────────────────────────────────────────────┘
```

### 服务端暴露的 5 个工具（所有 Harness 共用同一套语义）

| 工具 | 作用 | 对应能力层 |
|---|---|---|
| `praxis_search_workflows` | 按描述/触发词发现可用工作流 | 元认知与触发入口 |
| `praxis_context` | 创建工作流 run，返回实时 `preferences`、`lessons`（历史纠错）、步骤说明与输入契约 | 语义记忆 + 情景记忆 + 程序入口 |
| `praxis_step` | 执行服务端确定性步骤（`collect`/`dedup`/`compute`）或受控动作（`send-external`） | 程序性能力 + 权限网关 |
| `praxis_verify` | 校验产出文本与结构化数据；通过后 CAS 归档，需要外发的生成挂起审批单 | 交付验收闭环 |
| `praxis_feedback` | 把人的纠正写入情景记忆，下一刻所有 Harness 的 `context.lessons` 都能读到 | 跨端经验沉淀 |

---

## 快速开始

依赖：Python ≥ 3.11（本仓库本机开发使用 uv 管理的 Python 3.12）。所有环境隔离在项目 `.venv` 中，不污染全局 Python。

```bash
git clone https://github.com/will2zhaoyc/praxis.git
cd praxis

# 推荐用 uv 创建环境（没有 uv 时用 python3 -m venv .venv && .venv/bin/pip install -e ".[dev]" 亦可）
uv venv .venv --python 3.12
uv pip install --python .venv/bin/python -e ".[dev]"
# 之后也可以直接使用安装好的 CLI：.venv/bin/praxis

PY=.venv/bin/python

# 1. 先编译一次（生成 build/，pytest 中 MCP Skills 目录测试依赖它）
PYTHONPATH=. $PY -m praxis.cli build
# 若已通过 pip/uv 安装包，也可直接执行：.venv/bin/praxis build

# 2. 离线演示：不消耗任何模型 token，验证 3 个工作流 + 注入拦截 + 人工审批 + 防重放 + 跨端记忆共享
PYTHONPATH=. $PY -m praxis.cli demo

# 3. 自动化测试（12 项：stdio 与 HTTP 双传输、Skills sha256 校验、策略攻防、官方 JSON Schema）
PYTHONPATH=. $PY -m pytest -q

# 4. 启动常驻服务（Streamable HTTP /mcp + Skills 扩展 + /api/tools 桥接）
PYTHONPATH=. $PY -m praxis.cli serve --transport streamable-http --host 127.0.0.1 --port 8765

# 5. 若某次外部发送被挂起，管理员在本地审批签发一次性 token（token 绝不作为 MCP 工具暴露给模型）
PYTHONPATH=. $PY -m praxis.cli approve <request_id> --state-dir .praxis/server

# 6. 本机装有 claude / codex / dsh 时，可跑真实跨 Harness 评测
PYTHONPATH=. $PY -m praxis.cli eval \
  --harnesses claude-code,codex,dsh \
  --arms baseline,local-skill,thin-skill,mcp-resources \
  --all-cases --include-triggers --repeats 2 --concurrency 4 --timeout 240
```

> 说明：也可以免安装直接运行——所有命令前面加 `PYTHONPATH=.`，用 `.venv/bin/python -m praxis.cli ...` 即可。评测适配器的三家 CLI 路径自动从 `PATH` 或环境变量 `PRAXIS_CLAUDE_BIN` / `PRAXIS_CODEX_BIN` / `PRAXIS_DSH_BIN` 解析。

---

## 目录结构

```text
workflows/                    # 唯一工作流真源：workflow.yaml + evals.yaml + assets/
  schema/                     # 生成的 WorkflowSpec JSON Schema + 官方 Agent Plugins 1.0 schema
memory/preferences.json       # 个人语义偏好种子
fixtures/                     # 演示素材批次（周报、反馈工单、销售 CSV）
praxis/                       # 核心 Python 包
  models.py                   # Pydantic 规格（extra="forbid"）与摘要计算
  engine.py                   # 工作流状态机、确定性步骤、领域验证器、CAS 归档
  policy.py                   # HMAC-SHA256 一次性审批令牌签发/校验/消费
  memory.py                   # 语义偏好与情景纠错记忆存储
  mcp_server.py               # MCP v2 服务端：5 工具 + SEP-2640 Skills + skill:// 资源 + HTTP 桥
  spec.py                     # SKILL.md 渲染（standard 内嵌快照 vs thin 瘦路由）
  compiler.py                 # 跨 Harness 编译器（插件包与各家原生布局）
  bridge.py                   # 纯标准库桥接器（无第三方依赖，拷进任意工作区即可用）
  cli.py                      # build / serve / approve / runs / demo / eval
  eval/                       # 隔离运行真实 CLI 的适配器、并发评测与归因汇总
tests/                        # 12 项 pytest 测试
benchmarks/                   # 已清洗的实测汇总 JSON（summary / redteam / memory-relay）
scripts/                      # 评测后验合并、补跑、记忆接力与红队复现脚本
docs/                         # 背景、选型、架构、评测、接入、安全、路线图文档
.github/workflows/ci.yml      # GitHub Actions：自动 build + pytest
```

## 安全与许可

- 默认私有仓库；原始评测目录 `bench-results/`、服务端状态 `.praxis/` 与签名密钥文件均被 `.gitignore` 排除，不会进入版本库。
- 评测过程不修改你的 `~/.claude/settings.json`、`~/.codex/config.toml`、`~/.dsh/profiles/*` 等全局配置。
- 详细安全边界见 [docs/06-security-model.md](docs/06-security-model.md)。许可证：[MIT](LICENSE)。
