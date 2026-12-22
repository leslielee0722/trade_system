# 三市场趋势研究与模拟交易系统 · 2.8

默认配置见 [config/default.yaml](config/default.yaml)。日线 MA60 判断方向、20 日突破入场、MA30 跟踪离场。A 股与美股只做多，BTC 可双向。A 股使用本地账本，OKX 自动执行仅限模拟账户。系统按单个服务进程运行，调度器和并发锁均在该进程内。

## 本地开发

使用 Python 3.12、uv、Node 22。保护本地 .env，测试使用临时目录和模拟适配器。避免用同一套交易凭据同时启动多台调度器。

```bash
uv sync --frozen --extra web --extra dev
uv run --frozen --extra web --extra dev pytest -q
npm --prefix web ci --no-audit --no-fund
npm --prefix web run build
./scripts/start_local.sh
```

看板监听 127.0.0.1:8000。进入页面只读快照。首次启动可手动扫描，也可以等待定时任务。看板的框架参数仅在本进程有效，长期调整请改版本控制中的配置。切换版本或持仓期间改变规则会触发安全锁。应先核对委托、持仓、退出提示与保护单。

## 研究口径

```bash
uv run --frozen qsys backtest --start 2022-01-01 --end 2026-12-10 --venue demo
uv run --frozen qsys research --start 2022-01-01 --end 2026-12-10 --venue demo
```

网页和命令行共享预热、沪深 300 基准和行情截止检查。美股 demo 与 okx 分别按模拟和正式合约上市日限制入场，stock 允许完整股票历史。上市日快照位于 [inputs.py](src/quant_system/backtest/inputs.py)，新增标的须先核对。三者均使用股票价格代理，未建模交易所强平、深度和真实资金费。A 股静态研究池与动态扫描范围有差异。分段回放使用固定参数。成交表只包含已平仓交易，期末权益另含未平仓损益。

## 运行与恢复

- 服务仅在回环地址暴露 8000，公网走 Caddy HTTPS。生产环境须设置独立的 DASHBOARD_PASSWORD。保留 .env、data_store 和 reports，禁止提交密钥及账户记录。
- 保护单核对每两分钟执行一次，超过五分钟标记过期。对账异常、账户回撤超限或余额无法核实会暂停自动交易。账户峰值按环境与 API Key 区分，入金、出金和换密钥需人工复核。关闭通知时须主动查看预警。
- 只有能唯一匹配开仓委托、成交和完整生命周期的单笔模拟仓位才自动结算。加仓、分批退出、旧账和缺失回执保留差异，须核对交易所记录。急停全平是独立的显式指令，须核对最终仓位。
- 在已配置 SSH 主机 quant-cloud 的开发机执行 `./scripts/deploy_revision.sh`。仅发布已推送的 main 顶端提交。云端先锁定发布、保存旧镜像并验证 SQLite 备份，再用断网容器对副本演练迁移。仅重建应用，健康检查失败时回退镜像和代码，保留账本新增记录。CI 使用相同入口，需配置部署密钥及已核实的 SSH 主机指纹。
- 云端仓库根目录执行 `python3 scripts/backup_ledger.py` 生成当天快照，按日期清理超过 14 天的日备份。发布前快照单独保留。恢复数据库前先停写并备份现状，核实恢复点之后的委托、成交、仓位与 WAL，禁止自动用旧库覆盖运行中的账本。单机本地备份无法覆盖主机丢失。
