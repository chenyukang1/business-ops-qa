# 运营问答助手｜一期设计

## 1. 目标与范围

让运营在飞书私聊里能查到一笔业务的当前状态，并在遇到异常时知道**发生了什么、依据是什么、还缺什么证据**。一期优先覆盖订单状态和到账／回调排查。由 Claude Agent SDK 根据已查到的证据决定下一步，支持在源码、日志和数据库之间往返查询。

少量业务术语用人工词表维护，每项记录术语、别名、业务定义及来源。词表回答「回调成功是什么意思」；具体订单是否回调成功，调用实时工具核实。企业知识库同步、索引和 RAG 留到后续。

## 2. 架构

```mermaid
flowchart TD
    Feishu["飞书企业自建机器人"] --> Ingress["接收事件：校验身份、去重"]
    Ingress --> Store[("应用数据库：会话、任务、审计")]
    Store --> Worker["后台 Worker：同一会话串行"]
    Worker --> Agent["Claude Agent SDK"]
    Agent --> Code["只读源码目录：Glob / Grep / Read"]
    Agent --> SLS["SLS MCP：日志与处理时间线"]
    Agent --> DB["数据库 MCP：业务状态与回调记录"]
    Worker --> Reply["校验答案和证据，回复原消息"]
    Reply --> Feishu
```

应用数据库保存会话、任务和审计记录，与作为业务数据源的生产只读库独立。首版部署一个 Python 应用和一个后台 Worker，使用应用数据库持久化待处理任务。

## 3. 飞书消息与用户会话

1. **接收**：使用飞书官方 SDK 长连接订阅 `im.message.receive_v1`，先接收企业内部已授权用户的私聊文本。以 `app_id`、`tenant_key` 和 `message_id` 去重；任务持久化后尽快返回，模型调用和数据查询交给 Worker。
2. **排队**：使用 `tenant_key + app_id + sender.open_id` 标识用户会话。同一会话按入队顺序执行，不同会话可并行。任务领取有过期时间，Worker 中断后可以恢复未完成任务。
3. **组装上下文**：按长度预算传入最近的已完成问答与本次问题。历史里的订单号可以用于理解「这笔」，历史状态只作上下文；用户问当前状态时重新查询。加载历史时按当前权限过滤。
4. **执行**：每条消息启动一次独立的 SDK 执行。应用数据库是用户记忆的来源；在所选 SDK 版本中关闭本地 transcript 写入，并在部署验证中确认。会话只保存脱敏后的问答及必要业务标识，原始日志、数据库结果和源码片段不进入跨轮记忆。
5. **回复**：校验证据引用和回复内容，先保存最终答案，再回复飞书原消息。发送失败时复用已保存的答案和同一飞书幂等键，发送前再次校验当前权限。

建议的应用数据结构：

| 表 | 内容 |
| --- | --- |
| `sessions` | 会话 ID、租户、应用、用户、最近活动时间 |
| `turns` | 入站消息 ID、处理状态、脱敏问答、证据引用、发送回执 |
| `tool_audit` | 会话与轮次、工具、目标服务或数据源、查询范围、耗时和结果状态 |

## 4. 源码目录与版本

应用配置 `CODEBASE_ROOT`，将其作为 Agent SDK 的 `cwd`。由部署流程准备只读源码快照，提供「服务名 → 源码子目录 → commit」映射，便于从 SLS 中的服务名、错误码或日志文本直接定位代码。

- **工具配置**：内置工具只启用 `Glob`、`Grep`、`Read`；MCP 只加载应用显式配置的 SLS 和数据库工具。源码通过 SDK 原生工具读取。
- **运行隔离**：`cwd` 是搜索起点，文件可见范围由运行环境控制。Agent 运行环境只挂载允许当前使用范围读取的源码，排除配置密钥及其他业务文件。数据库凭证、SLS 凭证和飞书应用密钥保留在相应的后端或 MCP 侧。源码、日志和数据库文本都作为分析数据处理。
- **版本核实**：查证线上逻辑时，优先用发布记录或日志中的发布版本核对快照 commit。回复引用仓库相对路径、行号和 commit。线上版本缺失或与快照不一致时，标注版本情况，将代码推断作为排查线索。

## 5. SLS 与数据库 MCP

| 工具示例 | 输入 | 返回 |
| --- | --- | --- |
| `get_order_status` | 订单号 | 当前状态、更新时间、可用于关联的流水号或 trace ID |
| `get_callback_status` | 订单号 | 回调状态、最近尝试时间和标准化错误码 |
| `search_trace` | 服务名、trace ID、起止时间 | 脱敏后的时间线、数据源和查询范围、结果是否完整 |

工具端使用应用绑定的飞书用户身份检查业务角色和数据范围。身份、生产数据源和可访问的 Project / Logstore 由服务端确定。数据库使用专用只读账号和固定参数化查询，SLS 使用限定资源的查询权限。工具统一控制时间窗口、行数、超时和返回字段，不开放任意 SQL 或 SLS 查询表达式。

Worker 设置每轮总超时、Agent 最大轮次和工具调用预算。工具明确返回查无记录、结果不完整、超时或无权限，供 Agent 在回复里区分。生产试点前确认哪些源码和数据字段允许发送给 Claude，以及模型服务的区域和数据留存要求。

## 6. 排查示例与回复格式

示例问题：「这笔订单支付成功了，为什么状态还没更新？」

1. **查数据库**：确认订单当前状态、更新时间和关联的 trace ID。
2. **查日志**：按 trace ID 定位回调处理，假设日志显示 `STATUS_CONFLICT`。
3. **查代码**：用 `Grep` 搜索错误码，用 `Read` 确认触发条件；如需确认回调前的订单状态，再查状态变更记录或相关日志。
4. **给结论**：说明当前业务状态、线上观察到的错误、对应代码版本，以及还有什么可以核实。

回复采用**结论 → 证据（来源和时间）→ 下一步**。应用校验证据引用来自本轮工具结果。数据库状态、日志事件与代码分支各自提供不同的证据：只有版本和触发条件都能与线上记录对应时，才确认具体原因。数据冲突或证据不足时，列出已有记录并说明缺什么。

## 7. 实施顺序与验收

| 阶段 | 验收标准 |
| --- | --- |
| 飞书与会话 | 私聊收发、代词追问、重复事件去重、重启后续聊、用户间隔离 |
| SDK 与源码 | 在配置目录内定位错误码并给出可核对的路径、行号和 commit；运行环境无法读取未授权文件 |
| 只读 MCP | 订单状态和 trace 查询可关联；越权、超时和不完整结果均能正确处理 |
| 跨源排查 | 一条真实业务链路能够从库状态关联到日志、再定位到代码；核实不了线上版本时明确说明 |

## 8. 部署配置

运行环境应把审核通过的源码快照只读挂载到 `CODEBASE_ROOT`，每个服务一个互不重叠的子目录。快照应排除符号链接、`.git`、本地 Claude 配置和含密钥的文件。使用专用运行账号及受限文件系统；应用在工具调用前还会校验实际路径和用户的服务权限。给应用数据库配置可持久化的本地目录，部署时保留 SQLite 主文件和 WAL 所在目录。

`ops.local.toml` 示例（相对路径从此文件所在目录解析）：

```toml
app_id = "cli_your_app"
state_db = "var/conversations.sqlite3"
access_file = "access.local.toml"

[postgres]
orders_view = "ops_read.order_status"
callbacks_view = "ops_read.latest_callback"

[services.payments]
directory = "payments"
commit = "0123456789abcdef0123456789abcdef01234567"

[services.payments.sls]
endpoint = "https://cn-hangzhou.log.aliyuncs.com"
project = "your-project"
logstore = "payments-prod"
trace_field = "trace_id"
scope_field = "scope_key"

[glossary]
"回调成功" = "接收方已确认回调；该状态不代表订单已到账。来源：请替换为本团队审核过的定义。"
```

对应的 `access.local.toml` 示例。可原子替换该文件更新授权，不用重启：

```toml
[[users]]
tenant_key = "your_tenant"
open_id = "ou_your_user"
services = ["payments"]
scopes = ["your_allowed_business_scope"]
```

生产 PostgreSQL 账号仅需视图 `SELECT` 权限。两个视图均按 `(scope_key, order_id)` 提供至多一行；标识和状态字段为文本，时间字段为 `timestamptz`。

| 视图 | 必需字段 |
| --- | --- |
| 订单状态 | `scope_key`、`order_id`、`status`、`updated_at`、`trace_id` |
| 最近回调 | `scope_key`、`order_id`、`status`、`attempted_at`、`error_code`、`trace_id` |

SLS 的 trace 和范围字段需要建文本索引，推荐保留完整标识的分词配置。范围值与 PostgreSQL `scope_key` 对齐；缺少范围字段的日志不会返回给模型。按需提供 `event`、`status`、`error_code` 和 `release_commit` 结构化字段（`release_commit` 为完整 commit 哈希），正文不传给模型。单次日志查询最多 24 小时、返回 20 条。

飞书应用开启机器人能力，订阅长连接 `im.message.receive_v1`，授予接收私聊和回复消息的权限，并把试点用户加入应用可用范围。使用环境变量或部署侧密钥管理注入以下值：

| 环境变量 | 用途 |
| --- | --- |
| `CODEBASE_ROOT` | 只读源码根目录 |
| `FEISHU_APP_SECRET` | 飞书应用密钥 |
| `ANTHROPIC_API_KEY` | Claude 服务密钥 |
| `OPS_PROD_DB_DSN` | 生产库只读连接串 |
| `ALIBABA_CLOUD_ACCESS_KEY_ID`、`ALIBABA_CLOUD_ACCESS_KEY_SECRET` | SLS 查询用 RAM 凭证 |
| `ALIBABA_CLOUD_SECURITY_TOKEN` | 使用 STS 凭证时设置 |
| `OPS_CLAUDE_MODEL`、`ANTHROPIC_BASE_URL` | 可选：指定模型或企业批准的模型网关 |

创建应用数据库的父目录（例如 `mkdir -p var`）后执行 `uv run --locked business-ops-qa --config ops.local.toml`。可先加 `--check-config` 验证本地配置。应用默认并行处理两个不同会话，可用 `--concurrency` 调整。飞书回复重试使用同一 UUID 并限制在飞书的一小时窗口内；未拿到确认回执且重试失败的记录保留为 `failed`，供人工核对。

## 参考文档

- [飞书：接收消息事件](https://open.feishu.cn/document/server-docs/im-v1/message/events/receive)
- [Claude Agent SDK：Python 参考](https://code.claude.com/docs/en/agent-sdk/python)
- [Claude Agent SDK：会话管理](https://code.claude.com/docs/en/agent-sdk/sessions)
- [阿里云：SLS MCP Server](https://help.aliyun.com/zh/sls/sls-mcp-server)
