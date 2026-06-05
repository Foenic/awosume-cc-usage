# 📊 CC Usage Monitor

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.9+-blue.svg" alt="Python Version">
  <img src="https://img.shields.io/badge/Dependencies-Zero-brightgreen.svg" alt="Zero Dependencies">
  <img src="https://img.shields.io/badge/Memory-%3C_100MB-success.svg" alt="Low Memory">
  <img src="https://img.shields.io/badge/License-MIT-green.svg" alt="License">
  <img src="https://img.shields.io/badge/Integrates%20with-cc--switch-orange.svg" alt="cc-switch Integration">
</p>

`cc-usage-monitor` 是一款专为 **[cc-switch](file:///Volumes/Foenic/demo/github/llm/adapter/cc-switch)** 设计的极度轻量、零依赖的 AI 用量与成本监控面板。

它直接以**只读模式**读取 `cc-switch` 的 SQLite 数据库，为您提供了一个成本优先、开箱即用的现代化暗黑风仪表盘。无需安装任何繁重的第三方依赖包，一键启动即可轻松掌握您的 AI 账单与使用细节。

---

## ✨ 核心特性

- ⚡️ **极度轻量，零依赖 (Zero-Dependency)**
  - 纯 Python 3 标准库（`sqlite3` + `http.server` + `json`）实现后端服务。
  - 仅包含一个静态 HTML 页面（内置响应式暗黑主题前端，无打包和繁重的构建流程）。
  - 极其高效的内存与 CPU 占用，运行时内存 **< 100MB**。
- 🎯 **与 cc-switch 深度协同**
  - **WAL 安全只读并发**：直接安全地连接 `~/.cc-switch/cc-switch.db`，使用只读 WAL 机制，绝不锁死或干扰 `cc-switch` 正常的读写流程。
  - **完全一致的过滤规则**：应用了与 `cc-switch` 相同的 proxy 请求去重算法，杜绝 proxy 与 session 重复计数的问题。
  - **精准的 Token 计算**：集成 `fresh_input_sql` 规整逻辑（排除 Gemini/Codex 缓存命中对输入 Token 重复统计的干扰），确保数据与 `cc-switch` 完美对齐。
- 📊 **多维度的用量与性能分析**
  - **模型级 & 服务商级统计**：多维度展示各个 AI 模型、API 提供商 (Provider) 的请求数、Token 吞吐、费用占比及成功率。
  - **延迟分析**：展示服务商的 P50、P95、P99 延迟，CPM (每百万 Token 成本) 实时计算，助您快速甄别高性价比和高可用性的接口。
  - **日志浏览器**：内置多功能日志查询与过滤功能，支持关键字 `q` 检索、分段分页及请求状态/报错分析。
- 💡 **智能成本洞察与预算控制**
  - **实时花费预测**：根据当日已耗费用，线性预测全天累计支出。
  - **预算限制监控**：实时展示今日支出占预算上限的百分比及超预算风险等级。
  - **缓存节省计算**：精确估算并汇总由 Claude / Gemini / Codex 缓存命中机制为您节省的金额。

---

## 🏗️ 架构与数据流

`cc-usage-monitor` 充当 `cc-switch` 的独立监控旁路。其数据流向如下所示，完全不干扰您的核心代理工作流：

```mermaid
flowchart TD
    subgraph CLI 工具和 Session
        A[Claude Code / Codex / Gemini CLI] -->|通过代理请求| B(cc-switch Proxy)
    end

    subgraph 核心数据层
        B -->|写日志/统计| C[(cc-switch.db sqlite3)]
    end

    subgraph 监控旁路 cc-usage-monitor
        D((server.py)) -->|WAL 安全只读连接| C
        E[浏览器 Web 仪表盘] <-->|JSON API| D
    end

    style C fill:#f9f,stroke:#333,stroke-width:2px
    style D fill:#bbf,stroke:#333,stroke-width:2px
    style E fill:#bfb,stroke:#333,stroke-width:2px
```

---

## 🚀 快速开始

### 前置条件
- **Python 3.9+**
- 已安装并运行 **cc-switch** (默认数据库路径存放在 `~/.cc-switch/cc-switch.db`)

### 一键启动
进入 `cc-usage-monitor` 目录，执行：
```bash
python3 server.py
```
默认会在本地启动一个 HTTP 服务器。访问：[http://localhost:3000](http://localhost:3000) 即可查看可视化面板。

### 环境变量配置

您可以利用环境变量自定义启动参数：

| 环境变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `PORT` | `3000` | 监控面板 Web 端口 |
| `CC_SWITCH_DB_PATH` | `~/.cc-switch/cc-switch.db` | `cc-switch` 数据库的绝对路径 |

**示例：**
```bash
# 更改端口为 4000，且手动指定数据库路径
PORT=4000 CC_SWITCH_DB_PATH=/path/to/cc-switch.db python3 server.py
```

---

## 🔌 API 接口速查

为了方便扩展或与其他工具整合，`server.py` 暴露了一套完整的 JSON API：

| 端点 | 请求参数 | 说明 |
| :--- | :--- | :--- |
| `GET /api/health` | - | 服务健康检查与 SQLite 数据库连接状态 |
| `GET /api/summary` | `app_type?`, `days?` | 获取选定周期和类型的成本、Token 消耗、缓存费用和成功率汇总 |
| `GET /api/model-costs` | `app_type?`, `days?` | 模型费用分布列表及百分比占比 |
| `GET /api/trends` | `app_type?`, `days?`, `interval?`, `date_start?`, `date_end?` | 成本与 Token 趋势图表数据（支持自定义日期范围及 10m/1h/1d 聚合） |
| `GET /api/provider-stats`| `app_type?`, `days?` | 各 Provider 请求量、成功率、P50/P95/P99 延迟及 CPM (每百万 Token 费用) |
| `GET /api/model-stats` | `app_type?`, `days?` | 模型级统计：请求量、总 Token、费用、吞吐比、平均延迟、成功率等 |
| `GET /api/logs` | `app_type?`, `model?`, `status?`, `q?`, `days?`, `page?`, `limit?` | 分页日志查询，支持复杂的去重过滤及全文关键字搜索 |
| `GET /api/insights` | `app_type?`, `days?`, `budget_limit?` | 预算进度、每日费用估算、今日对比昨日/上周增幅以及缓存优化建议机会 |
| `GET /api/app-types` | - | 获取目前已记录的所有 `app_type` 列表 |

---

## 🔒 安全性说明

- **只读连接 (Read-Only)**：程序在建立 SQLite 连接时显式设置了 `?mode=ro`。即使 API 被外部暴露，它也绝对无法修改数据库中的任何记录，确保您的配置与统计数据绝对安全。
- **WAL 模式并发**：利用 SQLite 的 WAL (Write-Ahead Logging) 特性，在 `cc-switch` 写入高并发日志时，监控面板读取不会发生锁表冲突。

## 📄 开源许可证

本项目基于 MIT 许可证开源。
