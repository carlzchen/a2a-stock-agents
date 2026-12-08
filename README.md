# Cyron Terminal · 基于 A2A 协议的多智能体行情终端

做给父亲用的看盘工具：说一句话或打一行字，就能看到行情、技术指标和多股对比。界面按"老人手机上能用"设计——大字、少操作、支持语音。
线上地址：https://a2a.cyronlabs.space:8443 （需要账号）

![概览](docs/overview.png)

## 架构

```
浏览器（手机优先）──HTTP/SSE──▶ Web 看板 + 编排 Client（FastAPI，DeepSeek 工具调用）
                                     │  A2A 协议：JSON-RPC 2.0，message/send · message/stream · tasks/get
                     ┌───────────────┼────────────────┐
                     ▼               ▼                ▼
              A 股行情智能体     美股行情智能体     技术指标计算智能体
              腾讯→东财→新浪     Yahoo→Stooq→东财   BOLL / MA / RSI / MACD / 九转
              （自动故障切换）   （自动故障切换）    （纯本地计算，不联网）
```

- **A2A 协议**（`a2a_protocol.py`、`a2a_server.py`、`a2a_client.py`）：每个服务在 `/.well-known/agent-card.json` 发布 AgentCard，Client 按名片发现能力、按 Task 生命周期调用，支持流式返回。
- **编排**（`client_agent.py`、`web_app.py`）：大模型只负责理解意图和选择工具；行情和指标全部由服务计算，回答里的数字来自工具结果。对话结果会直接驱动看板切换到对应个股、对比或周期。
- **数据源**（`datasource_cn.py`、`datasource_us.py`）：主备源自动切换，字段位置逐一实测核对；美股主源对机房 IP 限流时自动降级。
- **缓存**（`cache.py`）：Redis，不可用时降级为进程内缓存；日 K 线按交易时段定 TTL，盘中 2 分钟、休市缓存到下次开盘。
- **账号与自选**（`userdb.py`、`manage_users.py`）：登录限速，每人一份自选；存储自动识别 SQLite / PostgreSQL。
- **前端**（`static/`）：原生 JS + TradingView Lightweight Charts；语音输入走 SenseVoice 识别，支持朗读回答；终端风格布局（左自选、中 K 线、右对话）。

## 功能

- A 股、美股、港股、指数、ETF 行情；日 / 周 / 月 K；BOLL、均线、RSI、MACD、神奇九转
- 多股对比：并排 K 线或涨幅叠加
- 对话联动看板："看看宁德时代最近半年" → 看板直接切过去
- 语音提问、朗读回答
- 技术细节面板：展示每次调用了哪些智能体、耗时多少

## 本地运行

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env          # 填 LLM_API_KEY（DeepSeek 或其他 OpenAI 兼容接口），语音可选 ASR_API_KEY
printf '%s' '你的密码' | .venv/bin/python manage_users.py set demo --name 演示账号
.venv/bin/python run.py --web-only   # 拉起 3 个智能体 + Web，打开 http://127.0.0.1:8000
```

## 部署

`docker-compose.yml` 起 4 个容器（web、cn-market、us-market、indicator），共享服务器上的 Redis 和 PostgreSQL；Nginx 反代并启用 HTTPS 和 gzip，见 `deploy/`。上线前先在预览环境验证，再备份、切换。
