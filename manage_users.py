"""账号管理（在服务器上、容器里执行）

  python manage_users.py set <账号> [--name 显示名] [--role admin|user]   新建账号或改密码
  python manage_users.py list
  python manage_users.py delete <账号>

密码不走命令行参数（会留在 shell 历史里）：交互式终端下会提示输入，
否则从标准输入读一行，例如  printf '%s' "$PW" | python manage_users.py set dad --name 爸爸
"""

from __future__ import annotations

import argparse
import getpass
import sys

import userdb
from config import HISTORY_DB


def main() -> None:
    parser = argparse.ArgumentParser(description="看盘台账号管理")
    sub = parser.add_subparsers(dest="action", required=True)
    p_set = sub.add_parser("set", help="新建账号或改密码")
    p_set.add_argument("username")
    p_set.add_argument("--name", default=None, help="页面上显示的名字")
    p_set.add_argument("--role", default="user", choices=["admin", "user"])
    sub.add_parser("list", help="列出账号")
    p_del = sub.add_parser("delete", help="删除账号（连同它的自选股）")
    p_del.add_argument("username")
    args = parser.parse_args()

    userdb.init(HISTORY_DB)
    if args.action == "set":
        password = getpass.getpass("密码：") if sys.stdin.isatty() else sys.stdin.readline().rstrip("\n")
        if not password:
            sys.exit("密码不能为空")
        userdb.set_user(HISTORY_DB, args.username, password, args.name, args.role)
        print(f"已保存账号 {args.username}")
    elif args.action == "list":
        for user in userdb.list_users(HISTORY_DB):
            print(f"{user['username']:<16}{user['display_name']:<16}{user['role']:<8}{user['created_at']}")
    else:
        userdb.delete_user(HISTORY_DB, args.username)
        print(f"已删除账号 {args.username}")


if __name__ == "__main__":
    main()
