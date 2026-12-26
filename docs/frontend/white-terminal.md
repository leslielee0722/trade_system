# 白底中文量化终端

[桌面概览](images/terminal-workbench-1440.png) · [桌面行情](images/terminal-signals-1440.png) · [手机概览](images/terminal-workbench-390.png) · [手机行情](images/terminal-signals-390.png)

本页对应实际应用的登录页和六个业务页面。[早期原型](prototype.html) 保留作设计历史。截图中的账户、持仓、标的行情与回测结果全部由测试程序虚构，仅供界面验收。

![桌面今日概览，使用虚构数据](images/terminal-workbench-1440.png)

## 从概览核查到具体记录

| 入口 | 核查方法 |
| --- | --- |
| 今日概览 | 先读账户限制与异常，再看美元权益、本地组合回撤和风险占用。四市场表可在行情与扫描进度间切换。 |
| 信号与图表 | 点市场名称或候选数，按代码、简称或市场筛选。选中标的后，价格图、成交量、均线与信号复核同步切换。 |
| 扫描进度 | 点状态查看具体批次。标的全部归类后仍可能缺少已确认的收盘数据。查看历史记录时，状态与分母跟随所选批次。 |
| 持仓与订单 | 对照交易所张数、本地仓位与保护覆盖。下单抽屉区分本地登记、模拟盘和实盘，未通过预检时列出阻断原因。 |
| 风控与对账 | 查看保护缺口和限制条件。顶部「禁止新开仓」保留已有仓位，紧急全平仍需在风控页单独确认。 |
| 回测与研究 | 查看批次、时间范围、成本与净值，在图中移动指针读取当天数据。 |
| 设置 | 核查账户、后台进程、扫描、交易所保护与告警送达。展开原始状态可核对后台返回值。 |

桌面直接显示六个业务入口。宽度不超过 760 像素时改为底部导航，研究和设置位于「更多」。表单可用键盘操作，下单抽屉内按 Tab 循环移动，按 Esc 关闭后焦点回到打开按钮。

## 显示口径

- 白底、深蓝文字、蓝色操作。沿用原系统绿涨红跌，涨跌数值同时显示正负号，异常和交易限制附文字。保留合约代码、任务编号与必要的产品名。
- 概览的偏离值为最近一次扫描的基准收盘价相对方向均线的变化率。各市场按自己的收盘日展示，横线中心为零，长度按本表最大绝对偏离归一化。缺数时显示横线。方向描述市场基准，具体开仓资格仍由账户许可和单笔预检判定。
- 候选参考价、计划止损、委托报价和已确认成交分别展示。切换标的后清除上一笔报价。快照失联后隐藏实时资金和下单入口，重试只读快照。
- 参考 [盈透 TWS 的标的联动](https://www.interactivebrokers.com/en/?f=%2Fen%2Fgeneral%2Feducation%2Fpdfnotes%2FWN-TWSIntroduction.php)、[TradingView 自选列表的行情组织方式](https://www.tradingview.com/support/solutions/43000745825-mastering-the-tradingview-watchlists/) 和 [QuantConnect 的回测结果分区](https://www.quantconnect.com/docs/v2/cloud-platform/backtesting/results)。行情与净值图使用项目已有的 Lightweight Charts。

## 复验

在已安装 Chrome、Node 22 和项目开发依赖的工作目录运行以下命令。省略 `TERMINAL_SCREENSHOTS` 时执行相同检查且不落盘截图。

```sh
npm --prefix web ci
npm --prefix web run build
TERMINAL_SCREENSHOTS="$PWD/reports/integration/white-terminal" npm --prefix web run test:ui
```

[日常流程](../../web/tests/daily-ui.mjs) 与 [终端检查](../../web/tests/terminal-ui.mjs) 使用本地构建和模拟接口。后者记录六页在 320、390、768、1024、1440 像素宽度的导航、背景、横向溢出与图表尺寸，输出截图及 `browser_results.json`。另测历史批次、候选联动、键盘、首次加载失败和恢复、扫描缺口，拒绝未预期的写请求。

提交后可用 `./scripts/run_paper_e2e.sh` 在隔离目录验证真实登录流程和模拟成交记录。测试不需要生产账户或交易所密钥。
