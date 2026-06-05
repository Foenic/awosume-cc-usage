# CC Usage Monitor

轻量级 AI 用量监控面板，直接读取 cc-switch 的 SQLite 数据，提供成本优先的可视化仪表盘。

## 特性

- **成本优先** — 成本数据在最显眼位置，Token 作为辅助信息
- **零依赖** — 仅使用 Python 3 标准库（sqlite3 + http.server + json）
- **极低资源占用** — 运行时内存 <100MB
- **暗色主题** — 简洁美观的暗色设计
- **3 核心视图** — 成本总览卡片 + 模型占比饼图 + 成本/Token 趋势图

## 前置条件

- Python 3.9+
- cc-switch 已安装并运行（数据库路径：`~/.cc-switch/cc-switch.db`）

## 快速开始

```bash
# 默认配置启动
python3 server.py

# 自定义端口
PORT=4000 python3 server.py

# 自定义数据库路径
CC_SWITCH_DB_PATH=/path/to/cc-switch.db python3 server.py
```

浏览器打开 `http://localhost:3000`

## API 接口

| 端点 | 参数 | 说明 |
|------|------|------|
| `GET /api/health` | — | 健康检查 + 数据库状态 |
| `GET /api/summary` | `app_type?`, `days?` | 成本摘要 |
| `GET /api/model-costs` | `app_type?`, `days?` | 模型成本分布 |
| `GET /api/trends` | `app_type?`, `days?` | 成本 & Token 趋势 |
| `GET /api/app-types` | — | 可用 app_type 列表 |

## 数据正确性

- 直接只读 cc-switch SQLite（WAL 模式安全并发读取）
- 应用与 cc-switch 相同的去重过滤器（避免 proxy + session 双重计数）
- 应用 `fresh_input_sql` 规范化（codex/gemini 的输入 Token 计算与 cc-switch 一致）
