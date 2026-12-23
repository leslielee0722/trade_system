# 三市场量化交易系统后续开发计划

基线为 [应用 2.9.0 · eb85e49](https://github.com/leslielee0722/trade_system/commit/eb85e49ae1bbafb2825a53e3600689805f2131dc)，策略为 `v2.8-execution`。本文依据 2026 年 12 月 23 日发布验收记录制定。下文的云端状态均指当时快照，每次实施前重新核对。

> **历史计划 T01–T16**　后续任务、执行顺序与进度统一见 [开发总计划](development_master_plan.md)。本页和 [T17–T28 集成计划](v3_integration_plan.md) 保留当时的交付范围和验收依据。

2026 年 12 月 23 日 12:48（北京时间）复查时，策略已切换至 `v3.0-shadow`，两笔旧模拟仓位均已关闭，版本安全锁已解除，自动交易和外部通知关闭。第 1 节保留 v2.9 发布时的历史快照。本文不授权操作账户、启用自动交易、发送外部通知或接入真实资金。

## 1. 交接基线与待解决的问题

| 主题 | 已有证据 | 仍需解决 |
| --- | --- | --- |
| 版本与发布 | [CI](https://github.com/leslielee0722/trade_system/actions/runs/51220053156) 测试与构建通过，部署步骤跳过，SSH 脚本完成发布。本地 121 项测试通过，浏览器检查过六页 | 补齐调度中断、故障回滚、异机恢复和长期运行证据 |
| 扫描 | 09:37 容器切换中断部分美股更新，09:38 人工补扫，09:40 完成。A 股候选 2,903 只，扫描 2,889 只，14 只不足 120 根日线 | 自动识别漏跑、区分预热不足和数据故障、阻止补扫追单 |
| 两笔旧模拟单 | BTC 的已匹配记录支持保护单止损，净损益与账本相差约 2.51 USDT。NVDA 在快照时仍持有空仓，保护数量匹配，旧 MA20 退出提示未处理 | 将用户看到的强平提示关联到具体事件。核查旧仓现状、退出意图和新旧规则差异。保护覆盖与退出完成分别验收 |
| 账本与风控 | 简单单笔完整平仓已有自动结算。监控每两分钟检查保护，超过五分钟标记过期。外部通知关闭 | 部分成交、加减仓、回执超时、资金变动和监控自身停摆都需要可验证的处理路径 |
| 研究 | 冻结包能离线重算基准。25 组历史数据均有部分来源未记录。A 股静态研究池与动态扫描池不同，美股使用股票行情代理 | 证明每一天可见的标的、行情、实际可成交价格和费用。独立验证策略在前向样本中的表现 |

### 1.1 固定一份不可改写的对照结果

研究区间为 2022-01-01 至 2026-12-10，按模拟合约上市日限制入场。期初 524,000 元，期末权益 633,379.27 元，其中已实现净收益 63,750.39 元、未实现净损益 45,628.87 元，分项存在 0.01 元舍入差。累计收益 +20.87%，年化 +3.91%，最大回撤 −10.14%。以上是历史模型结果。

- 成交表包含 A 股 20 条、BTC 54 条、美股 18 条已平仓记录。首仓和加仓可以属于同一笔交易，92 条记录不能视为 92 个独立样本。
- [现有集中度检查](../src/quant_system/backtest/framework_research.py)要求已平仓净收益为正、至少 30 条记录、前两大盈利记录占已平仓净收益低于 65%。本次占比 **94.5%**，该项未通过。后续同时报告按完整持仓周期合并的结果。
- 美股子组合收益 −14.96%。18 条中 4 条盈利，3 条加仓记录均亏损。样本很少，先复查入场、退出和成本，不能仅凭这三条记录删掉加仓规则。
- 原分配压力测试未见触线。固定 5、10、15 倍逐仓假设下分别有 1、22、104 个触线检查点。同一仓位可能重复计数，模型只改变假设抵押额，无法据此推算强平频率或判断旧单原因。

### 1.2 复核材料

仓库内的长期入口为 [使用说明](../README.md)、[默认配置](../config/default.yaml)、[云端开发说明](cloud_dev_guide.md) 和 [发布脚本](../scripts/deploy_revision.sh)。本机以下目录由 Git 忽略，转交时使用受控存储。缺少原件时标记证据缺失，禁止用新下载的行情覆盖原快照。

| 本机材料 | 用途 |
| --- | --- |
| `reports/audit_20261222_ba7350c/接管审计.md` | 旧单时间线、历史差异及未解决项 |
| `reports/release_eb85e49/发布验收.md`、`pytest.txt`、`pages.txt` | 发布、扫描、测试与页面检查基线 |
| 同目录的 `replay.zip`、`cloud_trades.csv`、`offline.json` | 冻结输入、逐条成交和离线复核结果 |

## 2. 交付顺序

以单人开发、复用现有 Python、SQLite 和前端为估算前提。人日包含实现与自动化测试，排除外部数据等待、历史材料补齐和自然交易日观察。先按下表拆分提交，第一批故障测试完成后再修订估算。

| 批次 | 优先级与任务 | 估算 | 离开本阶段的条件 |
| --- | --- | ---: | --- |
| M1 连续运行与事故核查 | P0 · T01–T03 | 6–10 人日 | 重启补扫有据可查，旧单形成证据清单，未知原因可阻断后续放行 |
| M2 执行安全与恢复 | P0 · T04–T08 | 12–20 人日 | 订单、保护、风控、权限和恢复演练通过。遗留差异继续锁定 |
| M3 数据与策略复核 | P1 · T09–T13 | 15–25 人日 | 给出分市场、可复算的保留、暂停或继续取样结论 |
| M4 前向验收 | P1 · T14–T15 | 6–10 人日加观察期 | 六页可追溯，影子报告完整，获准的模拟周期可独立核账 |
| M5 实盘前评审 | P2 · T16 | 1–2 人日 | 输出逐项证据和准入决定，默认维持关闭 |

研究数据整理可与 M2 并行。旧单证据不齐时继续离线开发和无写权限的影子验证，保留相关账户的风险锁。任何一个市场未通过时单独列出原因，组合收益不能替代该市场的验收。

## 3. M1 · 先消除漏扫和重复执行风险

### T01 · 持久化扫描任务与覆盖明细

- [x] **实施**　从 [服务入口](../src/quant_system/api/server.py) 提取调度逻辑至 [scan_jobs.py](../src/quant_system/live/scan_jobs.py)，在 [账本](../src/quant_system/live/ledger.py) 新增 Schema v6 增量表 `scan_jobs`、`scan_attempts`、`scan_symbol_results`。定时、手动、启动恢复共用 `ScanJobCoordinator` 入口（该阶段本地 `127 passed`，发布情况见本节交付记录）。
- [x] **验收**　[test_m1_scan_jobs_and_legacy_audit.py](../tests/test_m1_scan_jobs_and_legacy_audit.py) 使用可控时钟重放 09:37 中断，注入下载超时、14 只上市不足、停牌、过期、存储损坏和真实无信号 6 类结果，验证每只候选严格唯一分类且总和等于冻结候选数；候选池加载失败时 `universe_known=False`、`universe_count=None` 禁止全覆盖；重启后未完成任务仍可查（本地测试通过；证据：`reports/m1_t01_t03/pytest.txt`）。
- [x] **交付**　迁移与回退兼容性测试、脱敏中断样例及只读接口（`/api/scan/jobs`、`/api/scan/jobs/{id}`、`/api/scan/coverage`）已完成，已于提交 `fdc2c97` 发布至云端并通过断网迁移演练与启动补扫核验。

### T02 · 自动补扫、任务互斥与发布衔接

依赖 T01。涉及 [扫描器](../src/quant_system/live/scanner.py)、[交易时间](../src/quant_system/live/market_clock.py) 和 [发布流程](../scripts/release.sh)。

- [x] **实施**　在 [scan_jobs.py](../src/quant_system/live/scan_jobs.py) 与 [ledger.py](../src/quant_system/live/ledger.py) 实现按市场交易日计算应跑窗口、启动恢复、SQLite `UNIQUE(market, target_close_date)` + TTL 租约令牌防重复领取与旧进程失权拒写、完整冻结候选池统一排名、重试耗尽标记 `EXHAUSTED` 并落库告警（代码完成 · 本地验证通过）。
- [x] **执行边界**　恢复任务强制 `recovery_only=True`，所有信号标为 `SIGNAL_EXPIRED` 且 `approved=False`，`_execute_scan` 显式拒绝补扫结果进入委托队列；[release.sh](../scripts/release.sh) 与 `qsys release-drain` 接入发布前停领/排水/显式中断登记，保护监控 `ops.watch` 保持独立运行（代码完成 · 本地验证通过）。
- [x] **验收**　[test_m1_scan_jobs_and_legacy_audit.py](../tests/test_m1_scan_jobs_and_legacy_audit.py) 覆盖 09:37 中断、并发竞争、失权旧进程拒写、两次连续重启、重试耗尽、14 只次新股预热不足单列及与不中断运行逐标的一致的排序/评分核对，补扫获批委托 0（本地测试通过）。
- [x] **交付**　故障注入测试、排水脚本 `qsys release-drain` 与 `scripts/release.sh` 已于提交 `fdc2c97` 合入上线；启动自动零发单 `RECOVERY` 已在云端实测验证。

### T03 · 旧单复盘和退出原因审计

立即开展证据保全，不依赖 T01。涉及 [结算](../src/quant_system/execution/settlement.py)、[保护单](../src/quant_system/execution/protection.py) 与新增只读审计模块 [legacy_audit.py](../src/quant_system/execution/legacy_audit.py)。

- [x] **实施**　实现只读关联与 7 类退出原因枚举，按交易所事件编号分别记录交易所时间、本地发现时间与证据位置；新增仅追加表 `ledger_adjustments` 与只读接口 `/api/audit/legacy-positions`；2026-12-23 02:04 UTC 完成云端只读快照保全（零写入、未触碰旧仓，证据：`reports/m1_t01_t03/cloud_readonly_snapshot.json`）。
- [x] **BTC**　复算交易所净损益 `-14.516619934 USDT`（价差 `-14.320808`、手续费 `-0.245009984`、资金费 `+0.04919805`、强平罚金 `0.0`）vs 账本 `-17.029880 USDT`（差额 `-2.51326007 USDT`），确认 `PROTECTION_STOP_LOSS`（`posId=4197654040257785859`），还原平仓后 `873.27` 分钟延迟与 9 次误报/差异告警窗口；未匹配的用户强平提示保留为“待核实”并维持阻断（证据：`reports/m1_t01_t03/t03_legacy_audit_report.md`）。
- [x] **NVDA**　T03 初次只读复核时仍持有空仓 `0.78` 张，保护覆盖验收通过（`0.78/0.78` 张），当时尚未完成退出。复算 2026-12-18 提示日（收盘 `141.22`）旧 `MA20=139.31` 触发退出而新 `MA30=147.63` 未触发，复核日线 2026-12-22（收盘 `134.93`）均未触发；原始 `pending_exit` 在 Schema v5→v6 迁移中完整保留（证据：`reports/m1_t01_t03/t03_legacy_audit_report.md`）。
- [ ] **验收与交付**　早期审计归档于 `reports/m1_t01_t03/`。复查时 NVDA 已平仓，BTC 和 NVDA 均有账本调整。按 T20 补齐退出与调账证据，单独核实用户看到的强平提示。空仓对账通过不能关闭这项疑点。

## 4. M2 · 重构执行、风控和运维

### T04 · 建立可重放的委托与成交账本

依赖 T03 的事件模型。涉及 [OMS](../src/quant_system/execution/oms.py)、[模拟执行](../src/quant_system/execution/okx_auto_trader.py)、[event_ledger.py](../src/quant_system/execution/event_ledger.py) 和结算模块。

- [x] 将策略意图（`strategy_intents`）、委托（`oms_orders`）、成交（`order_fills`）、费用（`fee_events`）和持仓周期（`position_cycles`）分离；发送前持久化确定性客户端标识，按 `(environment, account_id, exchange_event_id)` 去重，未知/超时状态冻结同一意图禁止换标识重发（提交 `c8d6f10`）。
- [x] 使用 `Decimal` 原币种精度支持部分成交、撤单交错、分次加仓、分批退出与晚到资金费，超出舍入容差自动入 `reconciliation_discrepancies` 差异队列（提交 `c8d6f10`）。
- [x] [test_m2_execution_risk_ops.py](../tests/test_m2_execution_risk_ops.py) 验证乱序重复流重放三次及跨重启结果完全一致（`139 passed`）。

### T05 · 验证每次成交后的保护与账户风险

依赖 T04。涉及 [交易前风控](../src/quant_system/risk/pre_trade.py)、[交易所风险](../src/quant_system/risk/exchange.py)、[account_risk.py](../src/quant_system/risk/account_risk.py) 和 [运行监控](../src/quant_system/live/operations.py)。

- [x] `verify_post_fill_protection` 区分 `PROTECTED_OK`、`PROTECTION_MISSING`、`PROTECTION_OVER`、`PROTECTION_STALE`、`PROTECTION_UNAVAILABLE` 五态，按 `algoId` 去重防止互斥止盈止损重复统计（提交 `c8d6f10`）。
- [x] `evaluate_risk_matrix` 统一手动与自动新增风险校验（任何关键状态不可确认时新增敞口为零，保留只读监控与减仓/急停独立校验）（提交 `c8d6f10`）。
- [x] `account_cashflows` 分离入金/出金/划转/换密钥与策略损益，无法证明连续性时保留峰值并持久化冻结新增风险（提交 `c8d6f10`）。
- [x] 风控判定矩阵与故障单测全部通过（[test_m2_execution_risk_ops.py](../tests/test_m2_execution_risk_ops.py)）。

### T06 · 独立监控、告警和交易日历

依赖 T01，结合 T05 验收。涉及 [watchdog.py](../src/quant_system/live/watchdog.py)、[通知](../src/quant_system/live/notifiers.py)、[日报](../src/quant_system/live/daily_digest.py) 和 [交易时间](../src/quant_system/live/market_clock.py)。

- [x] 实现进程外独立看门狗 `ExternalWatchdog` 与 `qsys watchdog` / `/api/ops/watchdog`，分离四维健康状态并强制 5 分钟保护过期阻断新增风险；`AlertLifecycleManager` 实现同故障合并、重试、静默与恢复记录（提交 `c8d6f10`）。
- [x] 加固 `market_clock.py`，验证美股夏令时、提前收盘（黑五 13:00 EST）与 BTC 日线边界；超出日历覆盖范围抛出 `CalendarCoverageError` 禁止静默回退普通工作日（提交 `c8d6f10`）。
- [x] 本地 HTTP 接收器验收送达、故障合并与恢复回执，未经实际送达验证的外部通道显式标为 `UNVERIFIED`（[test_m2_execution_risk_ops.py](../tests/test_m2_execution_risk_ops.py)）。

### T07 · 拆分服务入口、权限与配置管理

依赖 T01 和 T04 的接口。涉及 [security.py](../src/quant_system/api/security.py)、[config_audit.py](../src/quant_system/core/config_audit.py)、[API](../src/quant_system/api/server.py) 和 [前端请求](../web/src/api.ts)。

- [x] 抽取安全边界与配置审计模块，交易/写入命令统一校验身份、角色、跨站 Origin/Referer、路径穿越与 ZIP 解压炸弹限制（提交 `c8d6f10`）。
- [x] 新增 `OPERATOR` 与 `READONLY` 角色边界（只读用户 `POST/PUT/DELETE` 返回 403）、日志/报告凭据脱敏 `redact_secrets` 与 `/api/health` 最小暴露（提交 `c8d6f10`）。
- [x] `ConfigAuditManager` 记录 `config_audit_log` 差异/哈希/操作者与回滚审计，持仓期间规则变化自动维持安全锁定（提交 `c8d6f10`）。
- [x] 权限矩阵、跨站写拦截、越权下载与配置回滚测试通过（[test_m2_execution_risk_ops.py](../tests/test_m2_execution_risk_ops.py)）。

### T08 · 可回退发布与异机恢复

依赖 T02、T04、T06。涉及 [备份](../scripts/backup_ledger.py)、[dr_rehearsal.py](../src/quant_system/ops/dr_rehearsal.py)、[部署](../scripts/deploy_revision.sh) 和 [CI](../.github/workflows/ci-deploy.yml)。

- [x] 升级 `scripts/backup_ledger.py` 输出 `manifest.json`、SHA-256 校验与可选 Fernet 加密异机副本；`check_reports_capacity` 与 `/api/ops/capacity` 提供容量预警并保护冻结基线与事故证据（提交 `c8d6f10`）。
- [x] 实现隔离灾备恢复核验器 `rehearse_isolated_restore` 与 `qsys dr-verify`，自动校验完整性、强制关闭自动交易并识别损坏备份与校验和不匹配（提交 `c8d6f10`）。
- [ ] 在真实异机环境完成全链路 RTO/RPO 定时复演后勾选。
- [x] 恢复核验代码、单测与容量清理预览已交付（[test_m2_execution_risk_ops.py](../tests/test_m2_execution_risk_ops.py)）。

## 5. M3 · 验证回测能否在模拟环境复现

### T09 · 建立按当日可见信息回放的数据集

可先离线实施，动态快照接入依赖 T01。涉及 [pit_dataset.py](../src/quant_system/backtest/pit_dataset.py)、[研究输入](../src/quant_system/backtest/inputs.py)、[来源记录](../src/quant_system/data/provenance.py) 和 [A 股股票池](../src/quant_system/data/a_share_universe.py)。

- [x] 实现 `PITSeriesStore` 时点版本化快照存储，记录可用时间/来源/复权口径/行情类型，保留修订前后版本，未知旧来源强制标为 `UNKNOWN` 不补填（提交 `16bc681`）。
- [x] **A 股 / 美股 / BTC**：支持按日动态候选与静态代表池区分标签、美股股票代理 vs 永续合约报价分级（`PROXY_ONLY_PRE_LISTING` / `PROXY_ONLY_NO_CONTRACT_QUOTE` / `TRADABLE_CONTRACT`）及逐市场覆盖清单（提交 `16bc681`）。
- [x] **验收**：[test_m3_pit_parity_validation.py](../tests/test_m3_pit_parity_validation.py) 证明修改未来拆股修订与未来行情完全不改变历史切片。

### T10 · 让回测和扫描共用决策规则

依赖 T09。涉及 [decision_kernel.py](../src/quant_system/strategies/decision_kernel.py)、[策略模块](../src/quant_system/strategies/framework_modules.py)、[仓位分配](../src/quant_system/risk/allocator.py) 和回测/扫描模块。

- [x] 抽取无网络、无落库副作用的纯决策核 `decide_bar_portfolio`，保持 MA60/20日突破/MA30 规则不变，统一输出方向、排名、止损、整手数量与拒绝原因（提交 `16bc681`）。
- [x] 构造同日多信号争用、跳空拒单与日线止盈止损同时触及（显式输出保守路径与替代路径）测试，验证相同输入决策差异为零且不同输入按 `DATA/TIME/RULE/ACCOUNT/EXECUTION_LIMIT` 归类（[test_m3_pit_parity_validation.py](../tests/test_m3_pit_parity_validation.py)）。

### T11 · 补齐成交成本与保证金压力模型

依赖 T04、T09。涉及 [cost_margin_model.py](../src/quant_system/backtest/cost_margin_model.py)、[保证金模型](../src/quant_system/backtest/margin.py) 和 [交易所适配器](../src/quant_system/execution/okx_adapter.py)。

- [x] 实现 `compute_cost_breakdown` 精确分列信号价、可执行报价、模拟成交价、内含滑点、显式费用/资金费/借贷与本位币汇总，无重复扣费（提交 `16bc681`）。
- [x] 实现阶梯维持保证金 `MarginRuleSnapshot` 与 6 情景压力评估（正常止损、跳空、止损失效、缺报价显式标 `indeterminate_points` 不计安全、延迟成交、多仓同时承压），通过手算样例验证（[test_m3_pit_parity_validation.py](../tests/test_m3_pit_parity_validation.py)）。

### T12 · 逐市场验证策略有效性

依赖 T10、T11。涉及 [market_validation.py](../src/quant_system/backtest/market_validation.py)。

- [x] 实现完整周期合并 `merge_trades_into_cycles`、E1 集中度检验（净收益非正标不适用且不通过）、连续块重采样 95% 置信区间 `block_bootstrap_expectancy_ci` 与逐市场裁决 `evaluate_market_verdict`（提交 `16bc681`）。
- [x] 已对冻结基线 `reports/release_eb85e49/cloud_trades.csv`（92 分腿→74 完整周期）输出分市场裁决（证据：`reports/m3_m5_evidence/e1_baseline_verdicts.json`）：A 股 19 周期 `INSUFFICIENT_EVIDENCE`、BTC 40 周期 CI 下界为负 `PAUSE`、美股 15 周期负收益 `INSUFFICIENT_EVIDENCE`；暂缓实盘评审。

### T13 · 扩展离线复现与研究归档

依赖 T09，完整验收依赖 T12。涉及 [extended_archive.py](../src/quant_system/backtest/extended_archive.py)、[研究归档](../src/quant_system/backtest/archive.py) 和 [研究审计组件](../web/src/components/ResearchAudit.tsx)。

- [x] 实现 `write_extended_bundle` 与 `verify_bundle_offline`，同时兼容旧版 v2.9 `replay.zip` 基准复算与新版 v3.0 扩展研究包校验（含 ZIP 安全防炸弹检查与文件篡改拦截）（提交 `16bc681`）。

## 6. M4 · 看板与前向运行

### T14 · 六个页面贯通同一条证据链

- [x] 在 [api.ts](../web/src/api.ts) 与 [WorkbenchPage.tsx](../web/src/pages/WorkbenchPage.tsx) 接入扫描窗口覆盖、分母未知提示、任务状态追踪及 M2–M5 只读审计/影子/准入接口（只读浏览不触发扫描或交易）。
- [ ] 在桌面与 390px 移动端视口完成新一轮全六页浏览器回归截图归档后勾选。

### T15 · 先影子运行，再核对模拟成交

- [x] **影子框架**　实现独立隔离数据库 [shadow_runner.py](../src/quant_system/live/shadow_runner.py)（`shadow_ledger.db`，零交易写权限）、按时完成率 vs 最终覆盖率分列（补扫成功保留原延迟记录）、钻取演练记录与 `/api/shadow/report` 只读接口（[test_m4_m5_shadow_and_readiness.py](../tests/test_m4_m5_shadow_and_readiness.py)）。
- [ ] **自然日观察期**　当前实现固定要求美股 20 个窗口，与暂停美股的配置冲突。按 T19 对启用市场分别统计连续观察、有效窗口及故障演练，完成迁移和前向验证后再勾选。

## 7. M5 · 实盘前评审

### T16 · 生成逐市场准入报告

- [x] 已提供四阶段评审引擎 [readiness_report.py](../src/quant_system/ops/readiness_report.py)、接口 `/api/readiness/report` 与命令 `qsys readiness-report`。复查发现部分输入固定为通过，原第一阶段结论需按 T18 重新取证。报告不得改变交易开关。
- [ ] 待完成 T15 影子观察期、核清旧仓与外部告警验证并取得人工明确授权后再进行实盘阶段评审。

## 8. 每次开发与发布的完成标准

1. **先复现。** 提交一个能稳定暴露问题的脱敏用例，注明影响的市场、账户环境、版本和故障时间点。测试只使用临时数据库、隔离目录与模拟适配器。
2. **再改动。** 单次提交只处理一项可独立回退的变化。交易规则、数据口径、基础设施分别记录。涉及数据库先验证旧库升级、新库重启及回滚兼容性。
3. **本地验证。** 从项目根目录运行与任务对应的测试，合并前执行全量回归。以下离线复核命令需要保留本地发布包。

   ```bash
   uv run --frozen --extra web --extra dev pytest -q
   npm --prefix web ci --no-audit --no-fund
   npm --prefix web run build
   .venv/bin/qsys replay reports/release_eb85e49/replay.zip
   ```

   基线复核应返回 `verified=true`、92 条已平仓记录、期末权益 633379.27。成交 CSV 的 SHA-256 为 `beb1b3d9bd8e7b5038a4e7fdd94aba9759cf945c569a4983b935946d0641ea20`。新规则使用新的对照包，继续保留旧版复算能力。

4. **发布验收。** 记录 Git 提交、CI、实际镜像、策略版本、环境与开关。比较发布前后持仓、活动委托、保护、账本完整性、未完成扫描和最新对账。至少观察一个完整的预定扫描窗口及其后一次保护检查。业务失败时按 T08 处理。
5. **归档与清理。** 在受控目录 `reports/<批次或运行编号>/` 保存测试、差异和恢复证据。仓库只保留脱敏用例、文档和代码。列出可重建缓存、过期构建产物和本次临时文件，逐项核对后清理。密钥、账本、WAL、备份、冻结行情、复现包和事故原始证据不得混入清理范围。
6. **更新待办。** 每个勾选项附提交编号、测试结果和证据位置。代码完成、已部署、观察通过分别记录。未覆盖条件保留未勾选状态。

### v2.9 阶段的第一批提交建议（历史记录）

| 顺序 | 具体改动 | 合并前检查 |
| --- | --- | --- |
| 1 | T01 增加扫描中断用例与任务表，T03 同步保全旧单证据 | 在账本副本上验证升级，原有信号与持仓不变 |
| 2 | T01 增加候选覆盖明细和只读接口 | 可区分预热不足、数据失败、扫描无信号和任务未完成 |
| 3 | T02 增加启动恢复与幂等测试，默认禁止补扫发单 | 与不中断运行逐项一致，重复重启无新增委托 |
| 4 | T02 接入发布流程，演练切换与回退 | 计划窗口可追踪，保护监控持续有记录，失败可安全停止 |
