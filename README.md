# Business Ops QA

面向运营的飞书问答助手。运营可以在私聊里查询业务状态、追问异常原因；助手使用 Claude Agent SDK 串联业务数据、日志和源码，给出带证据的结论。

## 一期范围

- **飞书私聊**：接收文本消息，每个用户有独立会话，支持「那这笔为什么失败」一类追问。
- **源码分析**：将只读代码目录配置为 Agent 的工作目录，用 SDK 自带的 `Glob`、`Grep`、`Read` 定位业务逻辑。
- **线上排查**：通过 MCP 查询阿里云 SLS 和生产只读库，先覆盖订单状态和到账／回调异常。
- **术语解释**：使用人工维护的少量业务词条。企业知识库检索（RAG）留到后续。

详见[一期设计文档](docs/design.md)，包括消息流、会话管理、工具权限和验收场景。

## 启动

使用 Python 3.14 和 [uv](https://docs.astral.sh/uv/)。先准备飞书企业自建应用、批准的只读源码快照、SLS 权限和两个 PostgreSQL 只读视图。配置样例、视图字段和环境变量见[部署配置](docs/design.md#8-部署配置)。

```bash
uv sync --locked
uv run --locked business-ops-qa --config ops.local.toml --check-config
uv run --locked business-ops-qa --config ops.local.toml
```

`--check-config` 检查本地配置和源码目录，不需要凭证、也不连接线上。启动后，在飞书私聊机器人发送「订单 ORDER-123 当前是什么状态？」，再追问「那这笔为什么还没回调？」。

运行本地测试：`uv run --locked python -m unittest discover -s tests -v`。
