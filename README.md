# 多市场自适应趋势量化交易系统 (Quant System)

覆盖 **A股（CNY · 1x只做多）**、**美股（USD · 多空最高5x）**、**BTC（USDT · 多空最高5x）** 的插件化量化研究与信号风控系统，遵循**「先做加法，再做减法」**工程原则。

## 核心架构
1. **底层风控宪法**：只做趋势不做震荡、绝不浮亏摊平、连亏 3 次强制冷静期、Profit Vault 提半留半利润金库、复利净值台阶降杠杆。
2. **三层自适应大势状态机**：周线 MA20 牛熊尺 + 道氏结构 + Kaufman 效率比（ER）/ ADX 震荡过滤 + 指数高位乖离限仓 + 宏观流动性（DXY/US10Y/ETF）+ 人工政策开关。
3. **分市场路由可插拔策略库**：
   - A 股 / 美股：`S1 蓄势突破` + `S3 Kaufman KAMA 自适应趋势`；
   - BTC：`S1 蓄势突破` + `S2 Vegas 隧道 (EMA 144/169)` + `S3 Kaufman KAMA`；
   - （`S4 结构形态` 与 `S5 急跌回踩` 源码保留于插件库，随时可开关回归消融）。
4. **三档确定性评分（低 / 中 / 高）**：低档（`<63`）过滤、中档（`63~72`）单仓位稳健复利、高档（`≥72`）试探起步 + 保本推损 + 浮盈金字塔加码（最高 5x）+ 加速赶顶分级止盈。
5. **全栈 Web 看板与 Webhook 推送**：FastAPI + React + TradingView Lightweight Charts 专业 K 线与净值图 + SQLite 手工持仓账本 + 飞书 / 钉钉 / 企业微信群机器人卡片推送。

## 本地快速启动（macOS / Linux）
```bash
# 1. 运行单元测试
uv run pytest

# 2. 运行三市场历史回测与 Kaufman 消融研究报告
uv run qsys research --start 2021-01-01 --end 2026-12-01

# 使用 Tony 原典规则模式进行回测
uv run qsys backtest --config-path config/tony_canonical.yaml --start 2021-01-01 --end 2026-12-01

# 3. 一键启动 Web 看板与后台定时扫描（http://127.0.0.1:8000）
./scripts/start_local.sh
```

## Docker Compose 一键云端 7×24 部署
```bash
docker compose up -d --build
```
访问 `http://<server-ip>:8000` 即可进入看板，数据缓存（`data_store/`）与报告（`reports/`）均通过卷持久化挂载。
