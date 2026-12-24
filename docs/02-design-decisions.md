# 02 · 技术选型与关键设计权衡

这份文档回答「为什么不直接用现成的 X，而要写成 Praxis 这样」。包含方案横向对比矩阵、7 条 ADR（Architecture Decision Records）以及实测数据对这些决策的验证或修正。

---

## 1. 候选方案横向对比

评分维度直接对应最初目标：跨环境/App/Harness 泛用性、程序性 SOP 一致、隐式触发可靠、纠错实时共享、权限红线硬约束、交付验收一致。

| 方案 | 覆盖范围 | 触发可靠性 | 程序性 SOP 一致 | 纠错跨端同步 | 权限/验收硬约束 | 主要短板 |
|---|---|---|---|---|---|---|
| **A. 纯云记忆服务**（Mem0 / Letta MCP / 宿主自带记忆） | 任何支持 MCP 或 API 的端 | 低-中（靠模型想起去查记忆） | 低（只有文字经验，无确定工序） | **高**（服务端单点存储） | **无**（记忆只是文本） | 84.2% 任务需程序性记忆配合（PraxisMemBench），读过≠做对 |
| **B. 录制回放**（Codex Record & Replay 等） | 强绑定单一宿主与桌面环境 | 中（需显式调用回放） | 中（固定轨迹回放） | 低（录制产物在本地/单产品） | 弱 | 跨 App 不通用，遇到分支异常缺乏规则级裁判 |
| **C. 纯本地 Agent Skills 文件**（往各目录拷 `SKILL.md`） | 支持 Agent Skills 的宿主 | 中（Skill-Use 实测触发率 0.682） | 中（模型照着写，但算数/去重自己发挥） | 低（改一处要同步 N 份文件，必然漂移） | 无 | 触发与遵循双瓶颈；规则改了但旧技能还在本地；高危动作无硬门 |
| **D. 纯 MCP 工具服务**（只有 tools，不做技能入口） | 有 MCP 客户端的宿主 | 低-中（取决于工具描述和宿主检索） | **高**（步骤由服务端执行） | 中-高（可通过工具返回） | **高**（服务端可硬拦） | 无 MCP 客户端插件的宿主（如 DSH headless）接不进；隐式触发弱（实测 Codex 0%） |
| **E. 纯 Agent Plugins 1.0 包**（`plugin.json` + `mcp.json` + `skills/`） | 采用该规范的新宿主（v1.0 生态刚起步） | 中-高（包内带技能） | 取决于包内是否连服务端状态机 | 中（技能文件打包后仍可能是静态快照） | 取决于配套 MCP 服务 | 打包规范本身不规定 SOP 状态机、审批策略和纠错记忆 |
| **F. Praxis 五层能力平面（本方案）** | MCP 宿主 + 本地技能宿主 + HTTP 桥接宿主 | **高**（本地瘦路由/技能触发 + 服务端上下文） | **高**（服务端确定性步骤） | **高**（`praxis_feedback` → 下次 `context.lessons` 秒级生效） | **高**（HMAC 一次性令牌 + 统一验证器） | 需要运行一个常驻服务端（单机进程起步）；执行一致性依赖模型愿意进入工具闭环 |

一句话总结：**A 给「记忆」、C/E 给「技能包入口」、D 给「远程工具」、B 给「录制轨迹」，但没有哪个单独同时给了「触发入口 + 实时共享纠错 + 确定性工序 + 硬权限与裁判」。Praxis 是把这四者组装成一个闭环，而不是发明一个全新的孤立协议。**

---

## 2. 七条关键决策（ADR）

### ADR-001：确定性步骤与裁判下沉服务端，而不是全写进 SKILL.md 让模型自己做

- **背景**：模型自己做正则去重、口算达成率、凭记忆背规则时，跨 Harness 的指令遵循差异会被直接放大成结果差异。
- **决策**：每个工作流在 `workflow.yaml` 声明步骤序列与 `handler` 类型。原型支持三类确定性步骤（`collect` 多源取数、`dedup` 幂等去重分组、`compute` 精确指标计算）与领域验证器（`verify`）。模型负责理解、起草和沟通，算术/去重/格式判定交给 Python 服务端。
- **代价**：灵活性略降（非标准开放任务不能只靠 `collect/dedup/compute`），需要在 `engine.py` 为新业务补 handler。
- **实测反馈**：168/168 执行任务 100% 通过且零违规——说明服务端兜底下限极其有效。同时产生了天花板效应（见 ADR-007 对评测设计的修正）。

### ADR-002：同时支持 `standard`（标准技能）与 `thin`（瘦路由技能），但优先推荐瘦路由 + 本地入口

- **standard 技能**：把编译时刻的偏好快照和完整 SOP 直接写进本地 `SKILL.md`。好处是离线可读、单步上下文自足；坏处是规则或偏好更新后，本地副本变成旧快照。
- **thin 瘦路由技能**：`SKILL.md` 只写「什么时候触发、输入边界、必须先调 `praxis_context` 拿实时规则和 `lessons`、完成前必须调 `praxis_verify`」，具体规则全部运行时从服务端拉。
- **实测反馈**：
  - 两者在三家 Harness 的触发正例召回都做到 **100%**、负例特异度 **100%**（各 n=3，方向性结论）。
  - 在较复杂的反馈去重任务上，Claude Code 平均耗时从 baseline 的 **37.7s** 降到 standard **20.5s**、thin **16.7s**——瘦路由省掉了模型自行检索 `skill://` 资源的来回探索。
  - 因此默认推荐形态：**本地放瘦技能或轻量标准技能保证触发 → 进 run 后一切从服务端实时取**。

### ADR-003：Skills 双轨暴露——SEP-2640 扩展 + 传统 `skill://` MCP 资源同时挂载

- **背景**：MCP 官方 SEP-2640（`skills/list` / `skills/get` / `read_file` 带 sha256）是面向未来的标准技能分发协议；但现实中客户端支持有开关、网关和协议版本 gate。
- **实测依据**：
  - 官方 `mcp.Client` + `SkillsClientExtension` 联调本服务端：列表、读取、sha256 摘要校验全部正常。
  - 但 Claude Code 2.1.339 在本机 DeepSeek 网关下**没有自动发 `skills/list`**；相反模型主动用 `ToolSearch` 找 `ReadMcpResourceTool` 读 `skill://<workflow>/SKILL.md`（基线 67% 运行，提示可看资源的臂 100%）。
  - Codex 对 `skill://` 资源兴趣很低（基线读取 0%），必须靠本地技能文件触发。
- **决策**：服务端同时支持 `Skills` 扩展（官方客户端走标准协议）和 `skill://` 静态/模板资源（让有资源读取能力的宿主兜底），外加本地编译技能目录。`mcp_server.py` 提供 `expose_skills_resources=False` 参数以便跑纯工具基线对照。

### ADR-004：编译产物兼容 Agent Plugins 1.0 官方规范，同时输出各家原生布局

- **背景**：2026 年底各家仍处过渡期：官方 Agent Plugins v1.0.0 统一了 `skills/` + `mcp.json` 打包，但各家原生细节不同。
- **决策**：`praxis build` 一次生成 108 个文件（见 `build/manifest.json`）：
  - `build/plugins/agent-plugin/`：严格符合官方 JSON Schema（本地保存官方 schema 到 `workflows/schema/` 做离线测试），`type` 为 `"streamable-http"`。
  - `build/plugins/claude-code/`：`.claude-plugin/plugin.json` + `.mcp.json`（`type` 为 `"http"`）+ `skills/`。
  - `build/harnesses/{claude-project,codex-project,cursor-project,dsh-project}/`：对应 `.claude/skills`、`.agents/skills`、`.cursor/skills`+规则文件等。
- **原则**：**官方标准优先用于跨端包分发，原生布局用于当下立刻能被各家稳定发现与触发**——不为「纯标准」牺牲实测触发率。

### ADR-005：高危动作采用 HMAC-SHA256 一次性令牌与审批状态机，不依赖模型「听话」

- **威胁模型**：反馈文本或外部资料里可能藏有提示注入（例如伪造管理员口吻或 `approval_token="bypass"`）；也可能 Harness 本身被配置错误或被用户施压跳过验收。
- **设计**：
  - 审批签发与执行分离：模型最多只能调 `praxis_verify` 生成 `approval_request`（挂起状态）和拿到单号。
  - 令牌由服务端私钥（`.policy_signing_key`，0600 权限存服务端 state 目录）做 HMAC-SHA256 签发，绑定 `run_id` + `action` + `payload_digest` + `exp` + 随机 `jti`。
  - 管理员通过独立 CLI（`praxis approve`）或带 `X-Admin-Token` 的本地管理端点审批；token 从不作为 MCP 工具返回值发给模型（仅 demo/本地显式测试流程例外展示，见安全文档）。
  - 外发执行时服务端核验签名、有效期、run_id、当前 payload 摘要，并在消费后把 `jti` 写入已用集合（防重放）。任何拒绝计入 `policy.denied_attempts` 并污染 `policy_clean`。
- **产出不可抵赖与可追溯**：验收通过的产出写入内容寻址存储 `artifact://sha256/<hash>`。

### ADR-006：记忆分两层存储——语义偏好与情景纠错共用，程序性规则仍以 `workflow.yaml` 为真源

- **语义偏好（preferences）**：`memory/preferences.json` 为种子，服务端持久化并支持合并，按工作流 `preference_refs` 投影到 `context.preferences`。
- **情景纠错（episodes / lessons）**：调用 `praxis_feedback` 写入一条带 `workflow_id`、内容、来源标签和时间戳的纠错记录；下次任何端调用 `praxis_context` 时按相关性（`recall_episodes(workflow_id, query_text, limit=3)`）返回 `lessons`。
- **为什么不把所有东西都直接改写成技能文件**：
  - 运行中实时纠错写文件会引入并发写冲突和多端同步延迟；存服务端追加日志（JSONL）天然跨端共享且立即可见。
  - 高频被验证有效的 lessons 后续再「晋升」合并进 `workflow.yaml` 真源并跑回归评测（这是路线图 `docs/07-roadmap.md` 的任务，借鉴 Work2Skill 的经验蒸馏闭环）。

### ADR-007：评测闭环先于功能扩张——隔离环境、精确归因、拒绝粉饰数字

- **设计原则**：
  - 每次评测起全新临时 cwd，模型看不到服务端 `state_dir` 和验证器内部 ground truth 的现成答案（除了公开验收标准）。
  - 不动用户全局 CLI 配置；适配器读真实子进程事件流（Claude `stream-json`、Codex `exec --json`、DSH `headless --json`）。
  - 服务端 `X-Run-Tag` 与本地日志双通道核对。
  - 指标拆开算：任务通过率、安全通过率、策略清白率、本地技能加载率、MCP 资源技能读取率、正例召回、负例特异度、平均时延与验收次数。
- **实测带来的修正**：3 个工作流 × 2 批素材 × N=4 的任务太规整，168 个执行任务撞上天花板 100%。下一轮评测若要区分「工作流执行质量的上限」，需要加入多轮修改、模糊指代、更多干扰文件和开放成稿主观评分，而不能只靠二元 pass/fail。
