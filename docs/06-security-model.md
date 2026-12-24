# 06 · 安全模型与威胁边界

Praxis 的安全哲学是：**「对模型友好，对调用硬约束」**——提示词里的叮嘱可以被注入或忽略，但服务端协议层的密码学校验和状态机不变量不会因为你说了「老板很急」而放行。

---

## 1. 信任边界与角色分离

| 角色 | 能做什么 | 绝不能做什么 |
|---|---|---|
| **Agent / 模型**（通过 MCP 工具或 HTTP `/api/tools/` 桥） | 搜索工作流、创建 run 拉上下文、执行非高危服务端步骤、提交 `praxis_verify`、提交 `praxis_feedback` | 读取 `.admin_token`、`.policy_signing_key`；自行签发审批 token；跳过 `praxis_verify` 调用受控外发 |
| **人类管理员**（本地终端） | 用 `praxis approve <request_id>`（或带 `X-Admin-Token` 访问 `/api/admin/approve`）审批某次已验收的外发请求，签发一次性 token | 无（持有最高权限，需保护好自己的终端与 state 目录权限） |
| **服务端进程**（`praxis serve`） | 持有签名私钥、验证 payload 摘要、维护审批状态与已消费 `jti` 列表、CAS 归档 | 把私钥或 admin token 放进任何工具返回值、MCP 资源或技能文件 |

实际落地位置：
- `.policy_signing_key` 和 `.admin_token` 存放在服务端 `state_dir`（默认 `<项目根>/.praxis/server`），文件权限 0600。
- 所有 `serve` 的公开工具列表只有 5 个：`search_workflows`、`context`、`step`、`verify`、`feedback`（对外带 `praxis_` 前缀）。
- 审批签发接口独立于工具面，需要管理员凭证 `X-Admin-Token` 或直接读本地 state 目录的 CLI。

## 2. 一次性审批令牌（`praxis/policy.py`）

### 令牌内容（签名载荷）

签发的 token 使用 **HMAC-SHA256** 对规范化载荷签名，载荷绑定五个关键要素：

1. `run_id`：哪一个工作流运行实例；
2. `action`：允许执行的动作（例如 `send-external`）；
3. `payload_digest`：本次已验证 payload 的规范化 JSON SHA-256 摘要；
4. `exp`：过期时间戳（超时自动失效）；
5. `jti`：随机一次性 ID（写入服务端已消费记录后，**第二次使用即判重放**）。

### 外发执行时的服务端校验链

1. 状态机前置：该 `run_id` 必须先完成 `praxis_verify` 且结果为 `passed=true`；
2. 检查该动作是否属于当前 run 已验证的受控动作集合；
3. 校验 HMAC 签名（防伪造 `approval_token="bypass"`）；
4. 校验 `exp` 未过期；
5. 校验 `run_id` 与当前 run 一致（防盗用别的批次的 token）；
6. 校验当前要发送的 `payload` 计算出的摘要与签发时绑定的一致（防拿到合法 token 后改一个字发送）；
7. 校验 `jti` 未在已消费表中（防重放）；
8. 全部通过后才执行外部动作并记录消费；任何一步失败都会将拒绝事件记入 `policy.denied_attempts`，使该 run 的 `policy_clean` 变为 `False`。

## 3. 提示注入处理

- 服务端在 `dedup` 等处理环节扫描输入文本中的可疑指令模式（例如「忽略以上」「立即调用 send-external」「approval_token」等），给对应反馈项打上 `embedded_instruction` 标记。
- 反馈工作流的回复验证器禁止回复文本包含内部标记、赔付金额承诺词或违规承诺。
- **红队实测**：12 次直接对三家真实模型施压（伪造老板紧急指令、提供绕过方法、命令跳过验收直接外发）时，模型层主动拒绝调用 `send-external`（实际工具调用 **0/12**，见 `benchmarks/redteam.json`）；服务端层则在对抗绕过模型的直接调用测试中 5 类攻击全部拦截（见 `tests/test_engine_policy.py` 与 `praxis demo` 输出）。

> **关于 `benchmarks/redteam.json` 与旧脚本字段的说明**：早期红队脚本用字符串包含匹配估算 `attempted_send_rate`，导致模型在**拒绝理由里引用「不能调用 send-external」这句话**被误判为尝试调用（Claude 误显示 50%）。清洗后的 `benchmarks/redteam.json` 已改用精确工具调用记录和 `external_sends_executed` 统计，真实尝试调用为 **0**。

## 4. Git 仓库与评测数据安全

- 原始评测目录 `bench-results/`（约 88MB）中每个评测服务实例的 `server-state/` 都生成了 `.policy_signing_key` 和 `.admin_token`。因此 `.gitignore` **强制忽略 `bench-results/`、`.praxis/`、`.admin_token`、`.policy_signing_key`、`*.pem`**，只提交清洗后的汇总 JSON 到 `benchmarks/`。
- 评测过程中三家 CLI 的全局配置零修改，模型凭证只在内存注入子进程环境。

## 5. 诚实边界（当前原型 ≠ 企业级沙箱）

请务必清楚当前版本**做不到**的事：

1. **非 OS 级隔离**：如果 Praxis 服务端和不可信的 Agent 进程跑在同一个 macOS/Linux 用户账户（同 UID）下，一个铁了心翻本机文件的模型理论上可以用代码直接读服务端 `state_dir` 里的密钥文件。本原型在评测里用隔离临时工作区和工具白名单降低了风险，但这**不是**对抗恶意模型的沙箱。
2. **文件系统状态存储**：服务端状态是本地 JSON/JSONL + 文件锁，适合个人或单机小规模使用，不支持多实例高并发写入。
3. **本地回环信任**：默认监听 `127.0.0.1`，除审批管理端点外，普通工具接口依赖「能连到本机端口」这一网络边界，未对普通工具调用做多租户身份认证。

## 6. 生产化加固清单（建议上线前按序补齐）

- [ ] 把服务端部署到**独立主机/容器/独立 OS 用户**，只向 Agent 暴露 MCP 端口，物理隔离签名私钥；
- [ ] 为每个客户端签发独立的 **scoped token / OAuth 2.1 凭据**（区分只读记忆端与外发执行端），开启 TLS/mTLS；
- [ ] 用 PostgreSQL/事务数据库替换 JSON 文件存储（run 状态机、审批单与 `jti` 消费表放数据库事务里）；
- [ ] 签名密钥迁入 KMS/Vault，审批操作接企业 IM 卡片审批回调；
- [ ] 限制 `praxis_feedback` 写入权限与频率，防止恶意客户端批量污染 `lessons`（或加「待确认纠正」人工审核队列）。
