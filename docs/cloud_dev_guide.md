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

# 构建前端并重启云端正式 HTTPS 生产容器（https://yuchi-quant.duckdns.org）
docker compose up -d --build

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
2. **`deploy-tencent-cloud`**（可选开启）：若在 GitHub 仓库 `Settings → Secrets and variables → Actions` 中添加私钥 `DEPLOY_SSH_KEY`，测试通过后将自动登录 `43.166.15.132:2222` 执行 `git pull --ff-only && docker compose up -d --build` 并做健康检查。

---

## 安全与备份护栏
- 云端 `.env`（权限 `600`）、`data_store/ledger.db` 与 `reports/` 均被 `.gitignore` 严格隔离，**永不进入 Git**。
- 云端服务器每日 `03:15` 自动备份 `ledger.db` 至 `~/backups/`（滚动保留 14 天）。
- 生产服务通过 Caddy 自动签发并续期 Let's Encrypt HTTPS 证书，访问地址：`https://yuchi-quant.duckdns.org`。
