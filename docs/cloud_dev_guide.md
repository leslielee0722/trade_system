# 云端开发与自动化运维指南

本项目已完成全栈云端开发迁移，支持 **腾讯云首尔服务器 Remote-SSH 一体化开发**、**GitHub Codespaces 浏览器/容器开发** 以及 **GitHub Actions 自动测试与部署**。

---

## 方式一：Antigravity / VS Code Remote-SSH 直连云端开发（主力推荐）

本机已配置 SSH 别名 `quant-cloud`（指向 `ubuntu@43.166.15.132:2222`），云端目录为 `~/quant-system`（已关联 Git 仓库 `origin/main` 并预装 `uv` + Python 3.12 + Node 22 + Docker）。

### 1. 连接云端工作区
1. 在 **Antigravity / VS Code** 中按 `Cmd + Shift + P` → 输入 **`Remote-SSH: Connect to Host...`** → 选择 **`quant-cloud`**。
2. 连接成功后，打开远程文件夹 **`/home/ubuntu/quant-system`**。
3. 之后所有的代码编辑、终端运行、单元测试、AI 编程协作和 Git 提交全部直接在云端服务器完成（本机不再需要保留开发环境）。

### 2. 云端常用开发命令
```bash
# 运行全部自动化单元测试
uv run pytest -q

# 开发模式（热重载，端口 8001 避免与生产 8000 冲突）
uv run uvicorn quant_system.api.server:app --reload --host 127.0.0.1 --port 8001

# 前端热重载开发（自动代理 API）
npm --prefix web run dev

# 查看生产容器实时日志
docker compose logs -f quant-system
```

### 3. 云端 Git 同步
```bash
git status
git add -A && git commit -m "feat: ..."
git push origin main
```

---

## 方式二：GitHub Codespaces 零配置云端开发

随时可在任何电脑或平板的浏览器中打开：
1. 访问 https://github.com/leslielee0722/trade_system
2. 点击 **`Code` → `Codespaces` → `Create codespace on main`**
3. 容器会根据 `.devcontainer/devcontainer.json` 自动安装 Python 3.12、`uv`、Node 22、依赖和 VS Code 插件，并自动转发 `8000`（看板）与 `5173`（前端热重载）端口。

---

## 方式三：GitHub Actions 自动测试与一键发布（CI/CD）

每次 `git push origin main` 后，`.github/workflows/ci-deploy.yml` 会自动执行：
1. **`test-and-build`**：在 GitHub 云端跑完 `uv run pytest -q` 与 `npm --prefix web run build`；
2. **`deploy-tencent-cloud`** 在配置 `DEPLOY_SSH_KEY` 时校验主机身份并调用 [deploy_revision.sh](../scripts/deploy_revision.sh)。未配置时部署步骤会跳过，工作流成功不能单独证明线上版本已切换。

人工发布时，在配置好 SSH 的开发机上确认目标为最新主分支并运行 `./scripts/deploy_revision.sh "$(git rev-parse HEAD)"`。脚本要求对应提交的 GitHub 检查通过。核对 [release.sh](../scripts/release.sh) 的发布日志、两个容器版本和实际运行状态。检查账户保护时效和订单增量。发布记录在服务器的 `~/backups/releases/release_audit.jsonl`。

---

## 安全与备份护栏
- 云端 `.env`（权限 `600`）、`data_store/ledger.db` 与 `reports/` 均被 `.gitignore` 严格隔离，**永不进入 Git**。
- 发布前数据库快照、宿主机计划任务与 Worker 日备份分开核验。容器的成功记录不能证明宿主机任务正常，反之亦然。
- 生产服务通过 Caddy 自动签发并续期 Let's Encrypt HTTPS 证书，访问地址：`https://yuchi-quant.duckdns.org`。

### Worker 加密备份的配置与恢复

以下适用于包含[第三轮修复](e2e_sol_round3.md)的版本。Worker 每日北京时间 08:35 运行。Compose 将 Web 和 Worker 的 `QUANT_BACKUP_DIR` 指向 `/app/data_store/backups/quant_bundles`，对应宿主机项目目录下的 `data_store/backups/quant_bundles`。部署后核对运行用户的写入权限、可用空间和备份保留策略。目录清单只展示最近 60 批，不自动删除旧密文。

1. 配置专用 Fernet 密钥 `QUANT_BACKUP_FERNET_KEY`，可通过进程环境或挂载的项目 `.env` 提供。优先使用非空进程变量。密钥需要另行保管，轮换后仍需保存对应旧批次的密钥。不要把密钥写入 Git、工单或备份目录。缺少密钥会使任务失败。
2. 系统在 A 股模拟账户写锁内复制主账本和 ptrade 账户文件，并在私有临时目录生成归档。临时文件在正常退出时清理。发布文件为 `.tar.gz.enc` 和批次清单。影子账本、资金费目录和修订日志存在时随包保存。加密只覆盖这条日备份流程，发布前快照和宿主机独立备份仍需各自检查。
3. 在设置页查看最近任务、文件时间、账户覆盖及异地同步状态。超过 26 小时、缺密钥、缺密文、漏 A 股账本或任务异常时会显示提醒。时间和文件存在性仅用于巡检，不能证明可以解密恢复。
4. 在独立临时环境中把 `verify_encrypted_backup_restore` 的 `bundle_path` 指向密文，使用对应批次密钥。核对 SQLite 完整性、资金费内容和 `credit_paper_verified`。如需比较源数据，`source_data_dir` 应指向同一时点的只读副本。运行中的账本在备份后会继续变化。空仓也需确认 A 股账户、委托、冻结资金与流水一致。
5. 只有独立主机真实恢复并完成比对后才能认定异机恢复通过。异地同步失败时保留本地密文并标记降级。没有有效的异地副本前，主机或本地磁盘故障仍会影响恢复。

### 恢复演练与重新接管

1. 保留原件。在无交易凭据、无调度器的独立环境中核对来源、文件大小、摘要和批次。发布前单库快照使用 `qsys dr-verify`。全量密文使用上面的恢复核验函数。两者只改临时副本，退出时清除副本。原始备份保留当时的交易配置。
2. 检查 `auth_sessions_empty`、`live_authorizations_empty`、`auto_trading_forced_off`、`new_orders_blocked` 与 `controls_verified`。前两项对应主账本进入演练前的状态。其余来自临时副本关闭现行 OKX、A 股与旧版开关并冻结新单后的复读。原始副本含旧登录、未用预检或残留实盘巡检状态时，即便可解密也不通过。多账户实盘账本另按清单逐一验证。参考[会话失效原则](https://cheatsheetseries.owasp.org/cheatsheets/Session_Management_Cheat_Sheet.html)。
3. 同时点比对时核对关键表行数及内容，包括资金、委托、成交、退出、扫描作业和影子记录。只比较可信源副本，不能用仍在写入的线上库推断备份损坏。缺表、影子库缺失、外键错误或值不符时保留两份原件及错误项。`dr_gate_passed` 还要求在独立主机上解密，调用者须有独立执行的实际证据。
4. 核验通过仅证明这次隔离演练。恢复服务前先停旧实例，禁用网络写入和新实例调度。在单独的待恢复副本上重新执行相同隔离措施，核实停单与会话清理。若尚有在途指令，保留其客户单号、回报和风险锁，逐笔对照 OKX。不得用备份覆盖后续成交、补下历史委托或同时启动两个执行实例。由本人重新登录、复核余额和保护单后再决定是否恢复交易。

[恢复检查](../src/quant_system/ops/restore_safety.py) · [合成故障测试](../tests/test_recovery_safety.py) · [实盘处置](../交易思路/策略规则/2026-12-26-实盘逐笔风控与巡检.md)

### 磁盘与备份巡检

巡检按各市场交易日历核对当前扫描，`scan_current` 展示应扫描的日期和实际状态。只有全部启用市场当前都完成时，`market_data_fresh` 才为真。遗漏、逾期、覆盖不足或无法查询时记录站内告警。正常执行中或尚未到期的任务保持待确认。历史未完成任务的总数和最近十项单列在 `scan_history_incomplete_count` 与 `scan_history_incomplete_recent` 中。恢复补扫可以补齐行情覆盖，不能据此追补历史订单。

宿主机每 15 分钟调用容器内的 `qsys watchdog`。使用 Compose 中的 `QUANT_BACKUP_DIR` 时检查最新密文、清单时间、SHA-256、A 股账户覆盖、最近一次备份任务失败及异地同步失败。指定旧式快照目录时仅检查非空的 `.db` 和 `.db.enc` 文件。出现 `NOT_MONITORED` 说明本次没有检查备份。排查时以 `backup_status` 为准，文件很新也可能损坏。校验通过不能替代解密和恢复演练。

磁盘按普通用户可用容量计算，使用率达到 85% 时记录告警。命令行巡检按故障类型合并重复事件并在恢复时关闭，设置页提示密文校验异常。站内记录和外部送达分开核验。容器无法运行时，现有宿主机任务也无法执行容器内检查，仍需独立的外部监控。

清理前先查 `df -h`、`docker system df -v` 和发布审计。维护期间与发布共用 `~/.quant-release.lock`。只按完整镜像 ID 清理由本项目生成、无标签、无容器引用且确认不需保留的旧镜像。保留版本标签、回退镜像、数据卷、账本及备份。新镜像先安装锁定的第三方依赖，再安装项目和写入提交号，便于源码更新时复用依赖层。
