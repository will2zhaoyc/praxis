# 01 · 项目背景与探索起点：从最开始的对话到今天

这份文档完整还原 Praxis 是怎么来的——包括用户最初提出的问题、我们调研了哪些资料、为什么否定几条看似顺手的路线、在什么共识下动手写代码，以及真实实验后得出的修正结论。希望隔一段时间（或者换另一个 Agent）回看时，不需要重新争论一遍初衷。

---

## 1. 最初的问题：比「云记忆」更强的能力是什么？

项目源于一段很朴素但很难得的真实体感：用户平时会在多个环境、多个 App、多个 Agent Harness（当时本机同时装着 Claude Code、Codex、DeepSeek Harness 等）之间切换，发现**同一个模型在不同壳里的表现不一样，更关键的是它们都不懂「我平时是怎么干活的」**。

用户提出的原始设想（大意逐字保留）：

> 想探索一种能力，它听上去像云记忆，但比记忆要强得多。让不同环境、不同 app、不同 Harness 的 agent，在接入这种能力后，都对我的工作流非常熟悉，在做真实任务时，都能有差不多的表现。这种应该怎么去做，有现成能力么。

这里面其实藏着三个不同层次的问题，而「云记忆」只解决了其中第一个的一半：

1. **事实与偏好层**：我喜欢什么格式、汇报给谁、忌讳什么词、上次你哪里做错了被我纠正了。
2. **程序性 SOP 层（Know-how）**：做一份周报/一次工单分类，先拉哪些源、怎么去重合并、必须做哪几步计算、什么顺序交付。这不是「知道一条事实」，而是「按正确工序做事」。
3. **约束与验收层（Governance & Verifier）**：哪一步绝不能自动执行（比如直接对外发消息）、产出什么样算合格、所有端是不是用同一个标准打分。

如果只做云记忆，你会得到一份「大家都读过的长篇说明书」，但 Agent 读不读、读完遵不遵循、记不记得触发、执行时会不会算错数、模型换一家后规矩能不能硬守住，全部没有保证。

---

## 2. 调研阶段（2026-12）：业界已有能力到底走到哪一步了

在写代码前，我们先盘点了 2026 年 12 月这个时间点的标准、商业方案与实证研究，确认「现成能力」的边界。

### 2.1 标准与产业动向：上下文与能力正在标准化，但还没合成一个东西

- **Interoperable Context（2026-12-07 联署公开信）**：OpenAI、Notion、Microsoft、NVIDIA 等联署推动跨产品上下文互操作（[interoperable-context.org/letter](https://interoperable-context.org/letter)）。这和用户设想的方向高度一致：大家开始承认上下文不该锁死在单一 App 里。但它主要解决「上下文可携带」，没有直接给出「跨 Harness 工作流执行一致性与硬权限约束」的完整答案。
- **Agent Skills 开放规范与客户端矩阵**：`SKILL.md`（YAML frontmatter `name`/`description` + Markdown 正文 + 可选 `scripts/`、`references/`、`assets/`）正在成为跨宿主的技能包事实标准（[agentskills.io/specification](https://agentskills.io/specification)，[客户端支持矩阵](https://agentskills.io/clients)）。
  - 优势：渐进式披露（先读短描述触发，命中后再读正文/脚本），模型熟悉、加载便宜。
  - 短板：**它是「提示词文件」而非「契约服务」**——技能拷到各家目录后各自演化，版本漂移严重；你无法保证 Agent 一定触发它，也无法阻止它跳过规则。
- **MCP 2026-07-28 规范与官方 Skills 扩展（SEP-2640）**：MCP 官方引入 `skills` 扩展，支持 `skills/list`、`skills/get`、`read_file`（带 sha256 校验），客户端扩展见 [MCP Skills overview](https://modelcontextprotocol.io/extensions/skills/overview)、[协议规范](https://modelcontextprotocol.io/specification/2026-07-28)、[客户端矩阵](https://modelcontextprotocol.io/extensions/client-matrix) 与 [Claude 支持公告](https://claude.com/blog/skills-over-mcp-support-in-claude)。
  - 意义：技能可以由服务端**单点托管、按次分发**，天然解决多份本地拷贝不同步的问题。
  - 实测短板：标准很新，**各家宿主客户端落地不一致**（后文 §4.3 我们实测到了 Claude Code 开关未开时自动回退读 `skill://` 资源的有趣行为）。
- **Agent Plugins 1.0**：跨厂商插件打包规范（[agent-plugins.org/specification](https://agent-plugins.org/specification)）。
  - 正式 v1.0.0 统一的核心范围是 **`skills/` 目录 + `mcp.json`**（固定布局，`plugin.json` 里写 `$schema` 和 `name`，HTTP MCP 条目 `type` 固定为字符串 `"streamable-http"`）。Hooks 等能力尚未收进正式 v1.0 规范，所以编译器除了官方标准包外，还额外双写了 Claude / Codex 原生插件布局。

### 2.2 商业与现成方案：为什么它们单独都不够

- **记忆型云服务（如 Mem0 MCP、Letta Hosted MCP）**：Mem0（[文档](https://docs.mem0.ai/platform/mem0-mcp)）和 Letta（[文档](https://docs.letta.com/platform/hosted-mcp)）提供了很好的跨端共享记忆存储与检索 MCP。它们擅长「语义记忆/实体事实」，但不会替你执行确定性的业务去重、计算，也不会用统一验证器拦截一份不合格交付物；更不能替你对一次高危外发做密码学签名授权。
- **Codex Record & Replay（录制与回放，[文档](https://developers.openai.com/codex/record-and-replay)）**：能把人的操作录成可复用的工作流并回放，解决「演示一遍给 Agent 看」。但录制回放强绑定特定桌面/UI 与宿主环境，跨到另一个 App 或 Harness 时不通用，且遇到异常分支仍需要确定性的规则校验兜底。
- **Microsoft Work IQ**（[文档](https://learn.microsoft.com/en-us/microsoft-365/copilot/extensibility/work-iq/)）：在 M365/Copilot 生态内通过工作图谱提供组织上下文，属于单一平台内的上下文深化，不直接解决 Claude / Codex / 自研 Harness 的横向平权。

### 2.3 学术实证：为什么纯记忆和纯技能文件都被实验「打脸」

调研中四篇实证论文给了我们最关键的决策依据：

1. **PraxisMemBench**（[arxiv.org/html/2610.20022v2](https://arxiv.org/html/2610.20022v2)）
   - 个人助理类基准中 **84.2% 的任务需要「个人记忆 + 程序性记忆」同时到位**。
   - Claude Sonnet 4.6 依赖原生记忆时完整 Session 成功率只有 **20.6%**，而 Oracle（给到正确上下文与规则）达 **83.9%**。
   - 启示：**原生记忆「有」，不等于 Agent 在正确时刻「用对了程序」**。这直接解释了为什么只做云记忆不够。
2. **Skill-Use**（[arxiv.org/html/2604.04323v2](https://arxiv.org/html/2604.04323v2)）
   - 2600 组配对样本：技能触发率 **0.682**、遵循率 **0.658**、综合 SU **0.613**；**触发与遵循是两个独立瓶颈**，且模型/技能组合的排名**随 Harness 变化**。
   - 启示：光把 `SKILL.md` 扔进各家目录不能保证「不同环境表现差不多」，触发率本身就是跨端不一致的重灾区。
3. **ShellBench**（[arxiv.org/html/2606.14249v1](https://arxiv.org/html/2606.14249v1)）
   - 18 个模型 × 5 个 Harness：全量样本中模型差距中位数 **47.9pp**、Harness 差距 **8.3pp**；但只看前 5 强模型时，模型间差距缩到 **7.9pp**，而 Harness 间差距为 **9.6pp**。
   - 启示：当大家模型都不差时，**Harness 本身（工具设计、提示结构、运行回路）造成的差异已经和模型差异同量级甚至更大**。把关键逻辑从「壳的 prompt 编排」搬到「所有壳共用的服务端工具」能直接削平这部分 Harness 差异。
4. **Work2Skill / 经验蒸馏方向**（[arxiv.org/html/2610.12984](https://arxiv.org/html/2610.12984)）
   - 从真实工作轨迹中蒸馏技能跨模型迁移最高带来 **+6.4pp** macro Score 提升，但补不平执行模型之间的能力差距。
   - 启示：技能/规则共享有效且有上限，所以要搭配**服务端确定性步骤**和**统一验证器**来锁死下限，而不是指望技能文本弥补一切。

---

## 3. 形成架构假说并向用户拍板

基于上面的调研，我们向用户提出了核心判断（后来成为了 Praxis 的设计纲领）：

> 你想要的不是「共享云记忆库」，而是一个**跨 Harness 的工作流能力平面（Capability Plane）**：
> - **记忆**只放适合共享的部分（语义偏好 + 情景纠错），并且每次运行时实时拉取，而不是拷贝进各家静态提示词；
> - **程序性 SOP** 拆成「入口技能路由（负责触发）+ 服务端确定性步骤与验证器（负责执行与裁判）」；
> - **权限与红线**下沉到协议层（密码学审批令牌），不依赖模型听不听话；
> - 配一个**跨 Harness 真实评测闭环**，用数据验证「不同端表现差不多」是不是真发生了。

用户看完判断后拍板：**「我认为值得一试，你来实现试试吧。」** 于是项目进入原型实现与实测阶段。

---

## 4. 原型实现与实测演进（诚实复盘全过程）

原型当天经历了三个明显的认识跃迁：

### 4.1 从「写得出代码」到「协议与 Schema 真的对齐」

实现时踩掉的几个关键工程坑（后来全部固化成 pytest 回归测试）：

- **YAML 内联 JSON 冒号陷阱**：`workflow.yaml` 中 instruction 含内联 JSON 导致 YAML ScannerError，统一改为 `>-` 块标量。
- **MCP Python SDK v2.4.1 的真实 API 细节**：
  - 服务端类是 `mcp.server.mcpserver.MCPServer`；`Extension` handler 签名是 `(ctx, params)` 而非 `(params, ctx)`；Skills 类在 `mcp.extensions.skills.server.Skills` 与 `mcp.extensions.skills.client.SkillsClientExtension` 子模块而非顶层导出。
  - `SkillCatalog` 要求目录下确实存在 `SKILL.md` 才能构建 catalog——因此仓库里 **`pytest` 前先跑一次 `build`**（CI 中也是 `build` 在 `pytest` 之前）。
- **Agent Plugins 1.0 官方 Schema 细节**：`plugin.json` 不允许随便塞 `skills`/`mcpServers` 键（固定目录布局）；官方 `mcp.json` 的流式 HTTP `type` 是 `"streamable-http"`，而 Claude Code 项目 `.mcp.json` 里用的是 `"type": "http"`。这两个细节都通过了官方 JSON Schema 与 Claude/Codex 实测双重验证。
- **抓出一个真实的业务状态机 bug**：早期反馈外发的已验证 payload 列表带了 `draft_id`，而审批单生成时剥离了它，导致 `payload_digest` 不一致、合法审批后的第一次外发也会被拒。统一从 `run["state"]["verified_send_payload"]` 计算摘要后修复，`demo` 验证首次发送成功、第二次重放被拦截。

### 4.2 真实评测中的工程纪律：不污染宿主、不伪造归因

评测直接驱动了本机的三个 CLI 子进程，但严格遵守：

- **零全局配置改写**：不动 `~/.claude/settings.json`、`~/.codex/config.toml`、`~/.dsh/profiles/*`；Claude 用临时 settings 隔离 hooks，Codex 用临时 `CODEX_HOME` 软链 `auth.json`。
- **凭证内存传递**：DSH 的 `DEEPSEEK_API_KEY`、Claude 网关 token 只在 Python 内存中读取注入子进程环境，不写公开日志、不打印。
- **服务端精确归因**：每次子进程请求通过 `X-Run-Tag` 请求头带唯一 tag，服务端把 `client_tag` 精确落盘，避免并发评测时把 A 壳的行为算到 B 壳头上。
- **严格区分两类「技能加载」**：本地文件技能加载（`native_skill_loaded`）和通过 MCP `ReadMcpResourceTool` 读 `skill://...` 分开统计——否则 Claude Code 的「自救读资源」会污染「本地技能加载率」指标。
- **夹具事故透明披露**：中途发现 `fixtures/weekly/batch_2/meta.json` 漏建导致前 4 次 `batch_2` 验证读文件报错。团队没有偷偷抹掉，而是记录精确 epoch 切点（1798124873）、补齐真实 `meta.json`、写脚本补跑 4 个缺口样本，并在报告中公开披露剔除与补跑口径（有效执行任务 168 + 触发探针 72 = 240，加红队 12 + 接力 4 = 260 次原始模型调用）。

### 4.3 实测结果带来的三个认知修正

如果只看设想，我们原本可能会押注「Skills over MCP 服务端推送技能就够了」。真实数据告诉我们：

1. **纯服务端资源对触发不够**：Codex 在 `baseline`（服务端有 `skill://` 资源、本地无技能文件）下触发正例召回 **0%**；而**本地技能（或瘦路由技能）把三家的触发统一拉到了 100%**。所以「本地瘦路由触发 + 运行时拉服务端实时规则」不是多余设计，而是当前生态下最稳的触发姿势。
2. **协议支持要看实际网关开关，不能只看文档**：Claude Code 2.1.339 内置了 Skills over MCP 探测代码（`tengu_splendid_puzzle` 等开关），但在本机 DeepSeek 网关下没有自动调 `skills/list`，模型转而用 `ToolSearch` 自助找 `ReadMcpResourceTool` 读 `skill://`（基线 67%）。所以双轨暴露（SEP-2640 + `skill://` 资源）非常必要。
3. **验收闭环 + 确定性步骤能把跨端差距压到看不见（在执行任务上）**：168 个执行任务全 100% 通过，说明「下限一致」可以通过架构实现；但样本每工作流只有 4 次，出现天花板效应，后续要引入更开放的成稿任务才能测出上限差异。

---

## 5. 命名与仓库迁移由来

- 早期临时工程代号叫 `wfplane`（Workflow Plane 缩写），在当晚跑通了全部实验，但字面过于像「网络控制平面」，没有体现「个人工作方法/手艺/实践」的含义。
- 整理为正式开源仓库时定名为 **Praxis**：
  - 与 *memory*（记忆）形成清晰语义对照：记忆是陈述性知识（declarative memory），Praxis 关注的是程序性知识与受约束的实践（procedural knowledge & praxis）。
  - 短小好读，CLI 敲起来是 `praxis build` / `praxis serve` / `praxis demo`，MCP 工具名统一为 `praxis_context` 等 5 个。
- 本地路径迁移至 `/Users/leo/Documents/workspace/codes/will2zhaoyc/praxis`，远端同步为 GitHub `will2zhaoyc/praxis`（默认私有仓库）。原始评测日志里的 `wfplane_*` 是历史真实现场，未做篡改，在评测报告中已加注说明。
