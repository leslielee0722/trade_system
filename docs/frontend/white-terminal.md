# 白底中文量化终端

| 同一入口 | 模拟盘 | 实盘 |
| --- | --- | --- |
| 桌面概览 | [模拟账户](images/terminal-workbench-1440.png) | [实盘账户](images/terminal-live-1440.png) |
| 手机概览 | [模拟账户](images/terminal-workbench-390.png) | [实盘账户](images/terminal-live-390.png) |
| 信号与图表 | [电脑](images/terminal-signals-1440.png) · [手机](images/terminal-signals-390.png) | [电脑](images/terminal-live-signals-1440.png) · [手机](images/terminal-live-signals-390.png) |
| 操作面板 | [放大图表](images/terminal-chart-390.png) | [逐笔确认](images/terminal-live-check-390.png) · [平仓核销](images/terminal-live-closed-390.png) |
| 成交回执 | [模拟执行](images/terminal-paper-activity-390.png) | [核对本笔持仓与止损](images/terminal-live-receipt-390.png) |

实盘主动平仓后，在[平仓进度](images/terminal-live-close-progress-390.png)中直接核对。匹配成功后可在原页[查看成交与账单](images/terminal-live-close-matched-390.png)。

截图使用生产构建与虚构账户、行情和持仓。真实系统的操作步骤见[使用指南](README.md)。[早期原型](prototype.html)仅用于比较布局。

## 从概览到核对

| 当前任务 | 操作与判断 |
| --- | --- |
| 查看账户和四市场状态 | 今日概览把保护状态、账户权益、盈亏、持仓、回撤和风险占用放在前面。桌面并排显示四市场扫描、当前账户的最近执行与策略候选，手机优先显示最近一组执行。 |
| 找到标的 | 点放大镜或按 `⌘ K` / `Ctrl K`。搜索页面、持仓合约、候选与观察池标的。上下方向键选择，回车打开。切换标的会重置上一笔报价。 |
| 读图与复核 | 宽屏并列显示候选列表、K 线与成交量、信号复核。手机用横向标的栏切换。可查看最近 30、60、120 根或全部数据。拖动图下滑块或按左右键逐点读取，`Home` 和 `End` 跳到首尾。放大后按 `Esc` 还原。 |
| 核查扫描缺口 | 点击市场的扫描状态进入批次详情。归类完成与收盘数据完整分开显示。查看历史批次时，覆盖数和分母都取自所选批次。 |
| 核对成交和保护 | 持仓与订单下分持仓概况、执行记录和 OKX 委托。点未确认笔数直接筛出待处理委托，切回全部即可还原。检查合约、方向、交易所张数和止损覆盖。可按委托号、合约或状态查找。部分成交后撤单的记录可在两种筛选中找到。 |
| 确认交易环境 | 在同一个顶栏切换「模拟盘」和「实盘」，主导航、当前页面和图表保持原位。实盘标题标明真实资金。实盘开仓须先预检并勾选真实资金提示。回执合约、信号日期、价格关系或平仓记录不匹配时不可确认。预检过期、账户或标的状态变化后须重新核对。 |
| 处理风险提示 | 在风控与对账页展开限制原因。模拟盘顶部「禁止新开仓」会启用系统风控锁。实盘顶部「暂停开仓」只影响实盘。两项操作都保留已有仓位。模拟盘紧急全平需单独确认，仓位变化时重新核实。 |
| 分析回测 | 对比收益、回撤、净值、杠杆与交易成本。滑块和放大操作同行情图。修改回测参数时可还原当前批次。报告读取失败时可独立重试。 |
| 管理设置 | 按账户连接、自动交易、通知与扫描、变更记录分区。未保存修改离开前会提示。保存后核对回读结果，密钥保持脱敏。 |

桌面保留六个主入口。宽度不超过 760 像素时使用五项底部导航，从「更多」进入研究、设置、风险预算和观察池。确认窗口内按 `Tab` 或 `Shift + Tab` 移动，按 `Esc` 关闭可取消的弹窗，焦点回到原按钮。

## 数据口径

- 白底、深蓝文字、蓝色操作。沿用绿涨红跌，同时显示正负号和文字。保留合约代码、任务编号、产品名与计价单位。缺失或未核实的指标显示「—」或状态说明，真实零值按数值展示。
- 概览中的偏离表示基准收盘价相对方向均线的变化率。各市场按自身收盘日展示，横线中心为零，长度按本表最大绝对偏离归一化。市场方向、账户许可和单笔预检分别判断。
- 「更新状态」只读取应用状态。「同步 OKX 持仓」单独触发交易所同步。后台标签页暂停常规轮询，断网、超时或返回结构异常时隐藏当前资金及交易表单。恢复连接后重新核对。
- 候选参考价、计划止损、单笔报价与最终成交分别展示。单笔行情报价满 90 秒失效。实盘开仓单独核对 10 秒内的标记价与盘口。预检以服务端返回的截止时间为准，最长 60 秒。若提交结果不明，先核对委托、成交与保护状态。
- 模拟委托列表合并最近 40 笔和更早仍待确认的记录，实盘只展示该账户接口返回的委托。以 X 开头的股票代码默认原样保留，只有同一交易环境的记录能明确对应时才识别合约别名。

## 切换账户时的边界

| 内容 | 行为 |
| --- | --- |
| 导航与研究 | 两个账户共用菜单、市场数据、回测和策略审计。当前市场、标的、缩放范围和选中的 K 线保留。 |
| 账户与记录 | 只读更新当前账户。实盘可见时每 10 秒读一次状态。重新核对持仓、候选、委托和保护单，移除另一个账户的价格线和单号筛选。未提供的资金数据不拿另一个账户补齐。 |
| 预检与提交 | 模拟操作沿用原通道。实盘开仓只接受实盘候选，平仓只接受本账户的可平持仓。改量需重新预检和勾选，取消失败会报告结果不明。 |
| 返回与恢复 | 面板优先处理返回。离开详情后还原列表、筛选与阅读位置。浏览器前进和后退不切换账户。刷新回到模拟盘。 |
| 未授权或数据异常 | 可以切回模拟盘，保留市场和研究入口。实盘提交停用，持仓和保护结果标为待核验。 |

## 设计参考

借鉴 Apple 的[标签栏](https://developer.apple.com/design/human-interface-guidelines/tab-bars?changes=_5)、[工具栏](https://developer.apple.com/design/human-interface-guidelines/toolbars?changes=_10_7)和[警告](https://developer.apple.com/design/human-interface-guidelines/alerts)设计。主入口与账户选择分开，常用动作就近放置。对丢弃草稿、资金委托和风险操作明确说明影响及下一步。

参考 [盈透 TWS 的标的联动](https://www.interactivebrokers.com/en/?f=%2Fen%2Fgeneral%2Feducation%2Fpdfnotes%2FWN-TWSIntroduction.php)、[TradingView 自选列表的行情组织方式](https://www.tradingview.com/support/solutions/43000745825-mastering-the-tradingview-watchlists/) 和 [QuantConnect 的回测结果分区](https://www.quantconnect.com/docs/v2/cloud-platform/backtesting/results)。行情与净值图使用项目已有的 Lightweight Charts。

## 本地复验

使用 Chrome、Node 22 和项目开发依赖。从仓库根目录运行以下命令。省略 `TERMINAL_SCREENSHOTS` 可跳过截图保存。

```sh
npm --prefix web ci
npm --prefix web run build
TERMINAL_SCREENSHOTS="$PWD/reports/integration/white-terminal" npm --prefix web run test:ui
```

[日常流程](../../web/tests/daily-ui.mjs)、[终端检查](../../web/tests/terminal-ui.mjs)、[执行记录](../../web/tests/execution-ui.mjs)、[异常与恢复](../../web/tests/reliability-ui.mjs)和[账户切换](../../web/tests/account-ui.mjs)均使用隔离测试数据。覆盖 12 个视图，每个视图检查 320、390、768、1024、1440 像素五种宽度。账户切换单独对照 11 个页面在两个账户下的导航、布局和访问边界。保存截图时，`account-review.json` 记录双向切换结果，`browser_results.json` 记录布局检查，`reliability.json` 记录交互与异常场景。预期内的写入由测试代码接收，其他交易请求会导致检查失败。

如需在 WebKit 下复验切盘和确认面板，先用 `web/node_modules/.bin/playwright-core install webkit` 安装对应浏览器，再运行 `TERMINAL_BROWSER=webkit node web/tests/account-ui.mjs`。测试会从张数输入框向前和向后移动，检查「取消」和「刷新信号」可到达，未勾选时跳过禁用的提交按钮，按 `Esc` 取消后回到原入口。

使用 `./scripts/run_paper_e2e.sh` 在临时目录复验应用登录、模拟成交和逐笔确认。实盘流程使用模拟交易网关，不需要生产账户或交易所密钥。加 `--full` 可运行完整测试集。
