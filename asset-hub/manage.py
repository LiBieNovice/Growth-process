"""本地运维命令：python manage.py <command>。"""

from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path

from werkzeug.security import generate_password_hash

from app import create_app
from assetcore.assets import ImportFailure, dashboard_stats, import_excel, latest_import
from assetcore.db import connect, now_text


def _connect():
    app = create_app()
    return connect(app.config["DB_PATH"]), app.config


def _ask_password(prompt: str = "密码（至少 8 位）: ") -> str:
    first = getpass.getpass(prompt)
    if len(first) < 8:
        raise ValueError("密码至少需要 8 个字符。")
    if len(first) > 128:
        raise ValueError("密码过长（最多 128 个字符）。")
    if first != getpass.getpass("再次输入密码: "):
        raise ValueError("两次输入的密码不一致。")
    return first


def cmd_init(_args) -> int:
    _conn, config = _connect()
    print(f"数据库已准备：{config['DB_PATH']}")
    return 0


def cmd_create_user(args) -> int:
    conn, _config = _connect()
    username = (args.username or "").strip()
    if not 2 <= len(username) <= 32 or any(c.isspace() for c in username):
        print("用户名长度需为 2–32 个字符，且不能含空白字符。", file=sys.stderr)
        return 2
    if conn.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone():
        print("该用户名已存在；如需重置密码请使用 reset-password。", file=sys.stderr)
        return 2
    try:
        password = _ask_password() if not args.password_stdin else sys.stdin.readline().rstrip("\r\n")
    except (ValueError, EOFError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if not (8 <= len(password) <= 128):
        print("密码长度必须为 8–128 个字符。", file=sys.stderr)
        return 2
    with conn:
        conn.execute("INSERT INTO users(username, password_hash, created_at) VALUES (?,?,?)",
                     (username, generate_password_hash(password), now_text()))
    print(f"已创建管理员：{username}")
    return 0


def cmd_reset_password(args) -> int:
    conn, _config = _connect()
    row = conn.execute("SELECT id FROM users WHERE username = ?", (args.username,)).fetchone()
    if row is None:
        print("用户不存在。", file=sys.stderr)
        return 2
    try:
        password = _ask_password("新密码（至少 8 位）: ")
    except (ValueError, EOFError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    with conn:
        conn.execute("UPDATE users SET password_hash = ? WHERE id = ?",
                     (generate_password_hash(password), row["id"]))
    print(f"已重置 {args.username} 的密码；现有登录会话将失效。")
    return 0


def cmd_import_excel(args) -> int:
    path = Path(args.file).expanduser()
    if not path.is_file():
        print(f"找不到工作簿：{path}", file=sys.stderr)
        return 2
    if path.suffix.lower() != ".xlsx":
        print("仅支持 .xlsx 工作簿。", file=sys.stderr)
        return 2
    conn, _config = _connect()
    try:
        report = import_excel(conn, path, filename=path.name, mode=args.mode, sn_column=args.sn_column or None)
    except ImportFailure as exc:
        print(f"导入失败：{exc}", file=sys.stderr)
        return 1
    print(f"导入成功：{report['rows']} 条资产，工作表《{report['sheet']}》，改名 SN 列「{report['sn_column']}」。")
    for warning in report["warnings"]:
        print(f"提示：{warning}")
    return 0


def cmd_stats(_args) -> int:
    conn, config = _connect()
    stats = dashboard_stats(conn)
    last = latest_import(conn)
    print(f"数据目录：{config['DATA_DIR']}")
    print(f"资产总数：{stats['total']}（购入 {stats['purchase_count']} / 租赁 {stats['rental_count']}）")
    print(f"租赁到期：{stats['lease_expired']}；60 天内到期：{stats['lease_upcoming']}")
    if last:
        print(f"最近导入：{last['at']} · {last['filename']} · {last['rows']} 条 · SN 列「{last['sn_column']}」")
    else:
        print("尚未导入台账。")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="物序 · 资产管理台 本地运维命令")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("init", help="初始化数据库与目录")
    p.set_defaults(func=cmd_init)
    p = sub.add_parser("create-user", help="创建管理员（密码交互输入）")
    p.add_argument("--username", required=True)
    p.add_argument("--password-stdin", action="store_true", help="从标准输入读取一行密码（供自动化使用）")
    p.set_defaults(func=cmd_create_user)
    p = sub.add_parser("reset-password", help="重置管理员密码")
    p.add_argument("--username", required=True)
    p.set_defaults(func=cmd_reset_password)
    p = sub.add_parser("import-excel", help="从命令行导入《名下资产》.xlsx 台账")
    p.add_argument("--file", required=True)
    p.add_argument("--mode", choices=("replace", "merge"), default="replace")
    p.add_argument("--sn-column", default="")
    p.set_defaults(func=cmd_import_excel)
    p = sub.add_parser("stats", help="查看台账摘要")
    p.set_defaults(func=cmd_stats)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
