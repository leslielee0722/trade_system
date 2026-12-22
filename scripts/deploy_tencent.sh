#!/usr/bin/env bash
# 一键部署量化交易系统到腾讯云首尔服务器（支持复用 SSH 连接、安全不覆盖云端账本与密钥）
#
# 用法：
#   ./scripts/deploy_tencent.sh
#   SSH_USER=lighthouse ./scripts/deploy_tencent.sh
#   SSH_USER=root ./scripts/deploy_tencent.sh --bootstrap --sync-data   # 首次部署可选：同步本地历史数据（不覆盖云端已有文件）

set -euo pipefail

if [[ "${1:-}" != "--bootstrap" ]]; then
  exec "$(dirname "$0")/deploy_revision.sh" "$@"
fi
shift
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SERVER_IP="${SERVER_IP:-43.166.15.132}"
DOMAIN="${DOMAIN:-yuchi-quant.duckdns.org}"
SSH_USER="${SSH_USER:-ubuntu}"
SSH_PORT="${SSH_PORT:-2222}"
REMOTE_DIR="${REMOTE_DIR:-quant-system}"
SYNC_DATA="false"

for arg in "$@"; do
  case "$arg" in
    --sync-data) SYNC_DATA="true" ;;
    -h|--help)
      echo "用法: [SERVER_IP=43.166.15.132] [SSH_USER=ubuntu|lighthouse|root] [SSH_PORT=22] $0 [--sync-data]"
      exit 0
      ;;
    *)
      echo "未知参数: $arg" >&2
      exit 1
      ;;
  esac
done

CONTROL_PATH="/tmp/qsys-ssh-${SSH_USER}-${SERVER_IP}-${SSH_PORT}.sock"
SSH_OPTS=(
  -p "$SSH_PORT"
  -o ControlMaster=auto
  -o ControlPath="$CONTROL_PATH"
  -o ControlPersist=300
  -o ServerAliveInterval=30
  -o StrictHostKeyChecking=yes
)
TARGET="${SSH_USER}@${SERVER_IP}"

cleanup() {
  ssh -S "$CONTROL_PATH" -O exit "$TARGET" >/dev/null 2>&1 || true
}
trap cleanup EXIT

echo "============================================================"
echo " 部署目标: ${TARGET}:${REMOTE_DIR} (端口 ${SSH_PORT})"
echo " 同步本地历史数据 (--sync-data): ${SYNC_DATA}"
echo "============================================================"

echo "[1/5] 建立 SSH 连接（若未配置免密，仅需输入一次登录密码）..."
ssh "${SSH_OPTS[@]}" "$TARGET" "mkdir -p ~/${REMOTE_DIR}/data_store ~/${REMOTE_DIR}/reports"

echo "[2/5] 同步项目源码到云端（严格保护云端 .env、ledger.db 与历史报告）..."
rsync -avz --delete \
  -e "ssh ${SSH_OPTS[*]}" \
  --exclude='.git/' \
  --exclude='.venv/' \
  --exclude='web/node_modules/' \
  --exclude='web/dist/' \
  --exclude='__pycache__/' \
  --exclude='.pytest_cache/' \
  --exclude='.DS_Store' \
  --exclude='.env' \
  --exclude='.env.*' \
  --exclude='data_store/' \
  --exclude='reports/' \
  --exclude='certs/' \
  "${ROOT_DIR}/" "${TARGET}:~/${REMOTE_DIR}/"

if [ "$SYNC_DATA" = "true" ]; then
  echo "[2.5/5] 增量同步本地历史缓存（--ignore-existing，绝不覆盖云端已有文件）..."
  rsync -avz --ignore-existing \
    -e "ssh ${SSH_OPTS[*]}" \
    "${ROOT_DIR}/data_store/" "${TARGET}:~/${REMOTE_DIR}/data_store/"
fi

echo "[3/5] 远程检查 Docker、Swap、时间同步与 .env..."
ssh "${SSH_OPTS[@]}" "$TARGET" "REMOTE_DIR='${REMOTE_DIR}' SERVER_IP='${SERVER_IP}' DOMAIN='${DOMAIN}' bash -s" <<'REMOTE_SCRIPT'
set -euo pipefail

cd "$HOME/$REMOTE_DIR"

# 1. 确保已安装 Docker 与 Docker Compose 插件（兼容 Ubuntu 20.04）
if ! command -v docker >/dev/null 2>&1; then
  echo "  -> 未检测到 Docker，正在安装..."
  if ! curl -fsSL https://get.docker.com | sudo sh; then
    echo "  -> 官方脚本回退：直接安装核心 Docker 组件..."
    sudo DEBIAN_FRONTEND=noninteractive apt-get update -y
    sudo DEBIAN_FRONTEND=noninteractive apt-get install -y docker-ce docker-ce-cli containerd.io docker-compose-plugin docker-buildx-plugin
  fi
  sudo systemctl enable --now docker || true
  sudo usermod -aG docker "$USER" || true
fi

DOCKER_CMD="docker"
if ! docker info >/dev/null 2>&1; then
  DOCKER_CMD="sudo docker"
fi

if ! $DOCKER_CMD compose version >/dev/null 2>&1; then
  echo "  -> 正在安装 docker-compose-plugin..."
  sudo apt-get update -y && sudo apt-get install -y docker-compose-plugin
fi

# 2. 若物理内存 < 3GB 且无 Swap，自动补充 2GB Swap 防止前端构建 OOM
MEM_MB=$(free -m | awk '/^Mem:/{print $2}')
SWAP_MB=$(free -m | awk '/^Swap:/{print $2}')
if [ "${MEM_MB:-0}" -lt 3000 ] && [ "${SWAP_MB:-0}" -lt 1024 ]; then
  echo "  -> 物理内存 ${MEM_MB}MB，正在创建 2GB Swap..."
  sudo fallocate -l 2G /swapfile 2>/dev/null || sudo dd if=/dev/zero of=/swapfile bs=1M count=2048
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile >/dev/null
  sudo swapon /swapfile
  grep -q '/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi

# 3. 检查 NTP 时间同步（OKX API 要求误差 < 30 秒）
if command -v timedatectl >/dev/null 2>&1; then
  sudo timedatectl set-ntp true >/dev/null 2>&1 || true
  echo "  -> 系统时间状态: $(timedatectl | grep -E 'Local time|NTP|synchronized' | tr '\n' ' ')"
fi

# 4. 初始化 .env 并生成强随机看板密码（不覆盖已有密钥）
if [ ! -f .env ]; then
  GEN_PASS=$(openssl rand -base64 18 | tr -dc 'A-Za-z0-9' | head -c 18)
  cat > .env <<EOF
DASHBOARD_USER=admin
DASHBOARD_PASSWORD=${GEN_PASS}
OKX_API_KEY=
OKX_API_SECRET=
OKX_PASSPHRASE=
OKX_SIMULATED=true
OKX_TD_MODE=cross
OKX_PROXY_URL=
EOF
  chmod 600 .env
  echo ""
  echo "  ========================================================"
  echo "  [首次初始化] 已自动生成 Web 看板登录凭据（请立即保存）:"
  echo "    用户名: admin"
  echo "    登录密码仅保存在远端受限的 .env 文件中"
  echo "  ========================================================"
  echo ""
else
  chmod 600 .env
  if ! grep -q '^DASHBOARD_PASSWORD=.' .env; then
    GEN_PASS=$(openssl rand -base64 18 | tr -dc 'A-Za-z0-9' | head -c 18)
    grep -q '^DASHBOARD_USER=' .env || echo "DASHBOARD_USER=admin" >> .env
    sed -i '/^DASHBOARD_PASSWORD=/d' .env
    echo "DASHBOARD_PASSWORD=${GEN_PASS}" >> .env
    echo ""
    echo "  ========================================================"
    echo "  [安全加固] 已为现有 .env 补齐 Web 看板密码（请立即保存）:"
    echo "    用户名: $(grep '^DASHBOARD_USER=' .env | cut -d= -f2-)"
    echo "    登录密码仅保存在远端受限的 .env 文件中"
    echo "  ========================================================"
    echo ""
  else
    echo "  -> 检测到云端已有 .env 且已设置看板密码，保持不变。"
  fi
fi

# 5. 配置每日 03:15 自动备份 SQLite 账本到 ~/backups（保留 14 天）
mkdir -p "$HOME/backups"
chmod 700 "$HOME/backups"
CRON_JOB="15 3 * * * cp -p $HOME/$REMOTE_DIR/data_store/ledger.db $HOME/backups/ledger-\$(date +\%F).db 2>/dev/null && find $HOME/backups -name 'ledger-*.db' -mtime +14 -delete"
EXISTING_CRON="$(crontab -l 2>/dev/null || true)"
{
  printf '%s\n' "$EXISTING_CRON" | grep -Fv "data_store/ledger.db" | grep -v '^$' || true
  printf '%s\n' "$CRON_JOB"
} | crontab -

echo "[4/5] 构建并启动 Docker 容器（Caddy 自动申请/续期 Let's Encrypt 证书）..."
$DOCKER_CMD compose up -d --build

echo "[5/5] 等待服务健康检查、正式 HTTPS 证书签发与三市场连通性自检..."
READY="false"
for i in $(seq 1 45); do
  if curl -fsS http://127.0.0.1:8000/api/health >/dev/null 2>&1 && curl -fsS --resolve "${DOMAIN}:443:127.0.0.1" "https://${DOMAIN}/api/health" >/dev/null 2>&1; then
    READY="true"
    break
  fi
  sleep 2
done

if [ "$READY" != "true" ]; then
  echo "  [错误] 正式 HTTPS 服务未在 90 秒内就绪，最近日志如下："
  $DOCKER_CMD compose logs --tail=60
  exit 1
fi

echo "  -> 正式 HTTPS 证书健康检查通过: $(curl -fsS --resolve "${DOMAIN}:443:127.0.0.1" "https://${DOMAIN}/api/health")"
echo "  -> 三市场网络连通性检测："
$DOCKER_CMD exec quant-system /app/.venv/bin/python -c "
import requests
checks = [
    ('OKX API', 'https://www.okx.com/api/v5/public/time'),
    ('美股 Yahoo Finance', 'https://query1.finance.yahoo.com/v8/finance/chart/SPY?range=5d&interval=1d'),
    ('A股 东方财富', 'https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=1.000300&fields1=f1&fields2=f51&klt=101&fqt=1&end=20500101&lmt=2'),
]
for name, url in checks:
    try:
        r = requests.get(url, headers={'User-Agent': 'Mozilla/5.0'}, timeout=8)
        print(f'     [{name}] HTTP {r.status_code}')
    except Exception as e:
        print(f'     [{name}] 失败: {e}')
"
REMOTE_SCRIPT

echo ""
echo "============================================================"
echo " 部署完成！"
echo " 1) 确认腾讯云控制台「防火墙」已放行 TCP 443 / 80，且关闭明文 8000"
echo " 2) 浏览器 HTTPS 访问: https://${DOMAIN}"
echo " 3) 登录 Web 看板填写 OKX API 密钥后，务必在 OKX 后台绑定白名单 IP: ${SERVER_IP}"
echo " 4) 查看实时日志: ssh -p ${SSH_PORT} ${TARGET} 'cd ~/${REMOTE_DIR} && sudo docker compose logs -f'"
echo "============================================================"
