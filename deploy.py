"""远程部署助手（paramiko）：探针 / 上传 / 执行

密码从环境变量 DEPLOY_PASS 读取，不写进代码、不打印。
用法：
  DEPLOY_PASS=xxx python deploy.py probe
  DEPLOY_PASS=xxx python deploy.py upload
  DEPLOY_PASS=xxx python deploy.py exec -- "命令"
"""

from __future__ import annotations

import argparse
import os
import posixpath
import stat
import sys
from pathlib import Path

import paramiko

HOST = os.getenv("DEPLOY_HOST", "43.108.108.22")
USER = os.getenv("DEPLOY_USER", "root")
PASS = os.getenv("DEPLOY_PASS", "")
PORT = int(os.getenv("DEPLOY_PORT", "22"))
REMOTE_DIR = os.getenv("DEPLOY_DIR", "/opt/a2a")

LOCAL_ROOT = Path(__file__).resolve().parent
SKIP_DIRS = {".venv", "__pycache__", ".git", "node_modules", ".idea"}
# .env 是「环境相关」的：服务器上那份含共享基础设施密码，不能被本地开发版覆盖
SKIP_FILES = {
    "history.db",
    "history.db-wal",
    "history.db-shm",
    ".DS_Store",
    ".env",
}


def connect() -> paramiko.SSHClient:
    if not PASS:
        sys.exit("缺少 DEPLOY_PASS 环境变量")
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect(HOST, port=PORT, username=USER, password=PASS, timeout=20, banner_timeout=30)
    return client


def run(client: paramiko.SSHClient, command: str, timeout: int = 300, quiet: bool = False) -> tuple[int, str]:
    stdin, stdout, stderr = client.exec_command(command, timeout=timeout, get_pty=False)
    out = stdout.read().decode("utf-8", "replace")
    err = stderr.read().decode("utf-8", "replace")
    code = stdout.channel.recv_exit_status()
    if not quiet:
        if out.strip():
            print(out.rstrip())
        if err.strip():
            print(err.rstrip(), file=sys.stderr)
    return code, out + err


PROBE = r"""
echo "===== OS ====="
cat /etc/os-release 2>/dev/null | head -3
uname -m; nproc; free -m 2>/dev/null | head -2; df -h / | tail -1
echo "===== 已有软件 ====="
for c in docker docker-compose nginx python3 pip3 curl git rsync make; do
  printf "%-16s %s\n" "$c" "$(command -v $c || echo '(缺失)')"
done
docker --version 2>/dev/null; docker compose version 2>/dev/null; nginx -v 2>&1
echo "===== 监听端口 ====="
(ss -tlnp 2>/dev/null || netstat -tlnp 2>/dev/null) | head -25
echo "===== 防火墙 ====="
ufw status 2>/dev/null | head -5 || echo "(无 ufw)"
systemctl is-active firewalld 2>/dev/null || true
echo "===== 容器运行时 ====="
systemctl is-active docker 2>/dev/null || true
echo "===== 外网连通性 ====="
for u in https://qt.gtimg.cn/q=sh600519 https://push2.eastmoney.com/api/qt/stock/get https://query1.finance.yahoo.com/v8/finance/chart/AAPL https://pypi.org/simple/ https://api.deepseek.com; do
  printf "%-70s " "$u"
  curl -s -o /dev/null -m 12 -w "http=%{http_code} time=%{time_total}s\n" "$u" || echo "失败"
done
echo "===== 磁盘上是否已有部署 ====="
ls -la /opt 2>/dev/null | head
"""


def do_probe() -> None:
    client = connect()
    try:
        run(client, PROBE, timeout=180)
    finally:
        client.close()


def ensure_remote_dir(sftp: paramiko.SFTPClient, path: str) -> None:
    parts = path.strip("/").split("/")
    cur = ""
    for part in parts:
        cur += "/" + part
        try:
            sftp.stat(cur)
        except FileNotFoundError:
            sftp.mkdir(cur)


def do_upload() -> None:
    client = connect()
    uploaded = 0
    try:
        sftp = client.open_sftp()
        ensure_remote_dir(sftp, REMOTE_DIR)
        for local in sorted(LOCAL_ROOT.rglob("*")):
            rel = local.relative_to(LOCAL_ROOT)
            if any(part in SKIP_DIRS for part in rel.parts):
                continue
            if local.name in SKIP_FILES:
                continue
            remote = posixpath.join(REMOTE_DIR, rel.as_posix())
            if local.is_dir():
                ensure_remote_dir(sftp, remote)
                continue
            ensure_remote_dir(sftp, posixpath.dirname(remote))
            sftp.put(str(local), remote)
            if local.suffix in (".sh", ".py"):
                sftp.chmod(remote, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP)
            uploaded += 1
            print(f"  ↑ {rel}")
        sftp.close()
        print(f"\n共上传 {uploaded} 个文件到 {REMOTE_DIR}")
    finally:
        client.close()


def do_exec(command: str) -> None:
    client = connect()
    try:
        code, _ = run(client, command, timeout=1800)
        print(f"\n(退出码 {code})")
    finally:
        client.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("probe")
    sub.add_parser("upload")
    ex = sub.add_parser("exec")
    ex.add_argument("command")
    args = parser.parse_args()

    if args.action == "probe":
        do_probe()
    elif args.action == "upload":
        do_upload()
    else:
        do_exec(args.command)


if __name__ == "__main__":
    main()
