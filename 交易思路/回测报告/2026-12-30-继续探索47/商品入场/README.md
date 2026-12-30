# 商品入场窗核查 · 基线定义不符，停止

冻结问题为在 65,000 USDT 境外共池中仅将商品新仓突破从 55 日缩短到 40 日，BTC、美股、排序、风险、最多两级盈利追加、执行和费用不变，A 股独立。计划用 2012–2016 年代理训练期 JW、JF 各配常费及双费。每组要求累计净利及已平净利严格提升，最大回撤增加至多 1 个百分点，无停机，五年至少四年净增为正，扣掉最好一年仍为正。

**前置核查未通过。** [7.45 训练账户](../../2026-12-30-继续探索45/BTC/训练账户.csv)四条 control 均为 P301、U1C1B0BF。以 JW 常费为例，商品开仓 104 次，原共池费用 17,890.41 USDT，资金费 0。仅引用旧模拟记录。未加载行情、未复放、未触及验证期，无候选交易案例、收益或机会成本可报。

从仓库根目录追踪配置：

- `scripts/pools745/btc/train.py` 调用 `scripts/pools723/confirm/study.py` 和 `scripts/pools718/joint/engine.py` 的 build、install、simulate。训练分支创建 Batch，W/F 通过 `scripts/pools714/btcclose/model.py` 的 Channels 处理 BTC 票据。P301 决定资金比例。共池没有走仅 BTC 分支。
- `scripts/pools75/shared/model.py` 使用 load_panels，美股视图只替换 U。`scripts/pools74/offshore/portfolio.py:50` 按 case 解码，`execution.py:167–169` 按模式取票据。`scripts/pools74/offshore/panels.py:33–39` 与 Panel 的 single_signal 调用确定 C1 使用前 30 日高低点突破、90 日趋势和 30 日退出均线。55 日在 C2，同时对应 120 日趋势与 40 日退出。未发现该路径覆写商品窗。

改用 C2 会改变多项参数，直接测试 C1 的 30→40 又会反转原假设方向。因此不计算晋级指标，不作收益判断。

[静态核查程序](../../../../scripts/pools747/cm_entry/audit.py) · [四组旧账及配置](../../../../reports/pools747/cm_entry/audit.json) · [输入 SHA-256](训练输入锁.json) · [输出 SHA-256](核查输出锁.json)。五份代码与 7.45 直接训练锁相符，panels.py 等未列在该直接锁中的文件以本次读取版本为准。
