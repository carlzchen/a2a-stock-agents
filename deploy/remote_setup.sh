#!/usr/bin/env bash
# 在服务器上执行：创建 swap -> 构建启动容器 -> 配置 nginx 反向代理 -> 自检
# 幂等，可重复执行。
#
# 用法： BASIC_PASS='xxx' bash /opt/a2a/deploy/remote_setup.sh

set -euo pipefail

APP_DIR="/opt/a2a"
BASIC_USER="a2a"
BASIC_PASS="${BASIC_PASS:?需要 BASIC_PASS 环境变量}"
PUBLIC_IP="43.108.108.22"

cd "$APP_DIR"

hr() { printf '\n\033[1;36m===== %s =====\033[0m\n' "$1"; }

hr "1/5 交换分区（本机内存 1.6G，加 2G swap 作保险）"
if swapon --show 2>/dev/null | grep -q .; then
    swapon --show
else
    if [ ! -f /swapfile ]; then
        fallocate -l 2G /swapfile 2>/dev/null || dd if=/dev/zero of=/swapfile bs=1M count=2048 status=none
        chmod 600 /swapfile
        mkswap /swapfile >/dev/null
    fi
    swapon /swapfile || true
    grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
    sysctl -w vm.swappiness=10 >/dev/null
    grep -q '^vm.swappiness' /etc/sysctl.conf || echo 'vm.swappiness=10' >> /etc/sysctl.conf
    echo "已启用 2G swap"
fi

hr "2/5 构建镜像（第一次会比较慢，需要装 pandas / yfinance）"
docker build -t a2a-stock:latest .

hr "3/5 启动容器"
docker compose up -d --remove-orphans
sleep 5

printf '等待各服务就绪'
for i in $(seq 1 60); do
    if curl -fsS -m 2 http://127.0.0.1:8080/health >/dev/null 2>&1; then
        printf ' ok\n'
        break
    fi
    printf '.'
    sleep 2
done

echo
docker compose ps

hr "4/5 配置 nginx 反向代理（新增站点，不改动原有配置）"
if ! command -v openssl >/dev/null 2>&1; then
    apt-get update -qq && apt-get install -y -qq openssl
fi

HASH="$(openssl passwd -apr1 "$BASIC_PASS")"
printf '%s:%s\n' "$BASIC_USER" "$HASH" > /etc/nginx/.htpasswd-a2a
chmod 640 /etc/nginx/.htpasswd-a2a
chown root:www-data /etc/nginx/.htpasswd-a2a
echo "已写入 /etc/nginx/.htpasswd-a2a"

cp "${APP_DIR}/deploy/nginx-a2a.conf" /etc/nginx/sites-available/a2a
ln -sf /etc/nginx/sites-available/a2a /etc/nginx/sites-enabled/a2a

# 关掉默认站点对 IP 的抢占（保留其它域名站点不动）
if [ -f /etc/nginx/sites-enabled/default ]; then
    echo "提示：sites-enabled/default 仍存在（原站点 www.cyronlabs.space 继续正常服务）"
fi

nginx -t
systemctl reload nginx
echo "nginx 已重新加载"

hr "5/5 自检"
echo "-- 容器内 A2A 链路 --"
docker compose exec -T web python - <<'PYEOF'
import asyncio, sys
sys.path.insert(0, "/app")
from a2a_client import A2AClient, artifact_data, artifact_text, task_state
from config import CN_MARKET_URL, INDICATOR_URL, US_MARKET_URL

async def main():
    for name, url in [("A股", CN_MARKET_URL), ("美股", US_MARKET_URL), ("指标", INDICATOR_URL)]:
        card = await A2AClient(url).fetch_agent_card()
        print(f"  发现 {card['name']} @ {card['url']}  技能={[s['id'] for s in card['skills']]}")

    t = await A2AClient(INDICATOR_URL).send("calculate", {"expression": "1+1"}, text="1+1等于多少")
    print(f"  A2A 调用【指标计算智能体】calculate -> {task_state(t)} -> {artifact_text(t)}")

    t = await A2AClient(CN_MARKET_URL).send("get_quotes", {"codes": ["600519"]}, text="查行情")
    q = (artifact_data(t).get("quotes") or [{}])[0]
    print(f"  A2A 调用【A股行情智能体】get_quotes -> {q.get('name')} {q.get('price')} 量比={q.get('volume_ratio')} 源={q.get('source')}")

    t = await A2AClient(US_MARKET_URL).send("get_kline", {"symbols": ["AAPL"], "days": 60}, text="取日K")
    s = (artifact_data(t).get("series") or {})
    rows = (s.get("AAPL") or {}).get("rows") or []
    print(f"  A2A 调用【美股行情智能体】get_kline -> AAPL {len(rows)} 根")

asyncio.run(main())
PYEOF

echo
echo "-- nginx 门禁 --"
printf "  /health 免密      : %s\n" "$(curl -s -o /dev/null -m 5 -w '%{http_code}' http://127.0.0.1/health)"
printf "  未带密码访问首页  : %s（应为 401）\n" "$(curl -s -o /dev/null -m 5 -w '%{http_code}' http://127.0.0.1/)"
printf "  带密码访问首页    : %s（应为 200）\n" "$(curl -s -o /dev/null -m 5 -w '%{http_code}' -u "${BASIC_USER}:${BASIC_PASS}" http://127.0.0.1/)"
printf "  带密码问 API      : %s\n" "$(curl -s -o /dev/null -m 60 -w '%{http_code}' -u "${BASIC_USER}:${BASIC_PASS}" -X POST http://127.0.0.1/api/chat -H 'Content-Type: application/json' -d '{"message":"1+1等于多少？用工具算一下","session_id":"selftest"}')"
printf "  公网 IP 直连      : %s\n" "$(curl -s -o /dev/null -m 10 -w '%{http_code}' -u "${BASIC_USER}:${BASIC_PASS}" "http://${PUBLIC_IP}/health")"

echo
echo "-- 资源占用 --"
free -m | head -2
docker stats --no-stream --format "  {{.Name}}\t{{.MemUsage}}\t{{.CPUPerc}}"

echo
printf '\033[1;32m部署完成。浏览器打开： http://%s/  （用户名 %s，密码 %s）\033[0m\n' "$PUBLIC_IP" "$BASIC_USER" "$BASIC_PASS"
