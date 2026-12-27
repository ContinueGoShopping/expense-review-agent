"""共享独立服务库。初始化和模拟员工确认仅在本地执行。"""
import argparse
import asyncio
import secrets
import sys
from getpass import getpass

from app.database import SERVICE_DB, connection, initialize


def prepare(path):
    initialize(path)
    key = path.parent / "jwt.key"
    if not key.exists():
        with key.open("xb") as output:
            if sys.platform != "win32":
                key.chmod(0o600)
            output.write(secrets.token_bytes(48))


def accounts(path):
    from app.auth import DEMO_ROLES, provision

    with connection(path) as db:
        known = {r[0] for r in db.execute("SELECT account_id FROM accounts")}
    passwords = {}
    for name in DEMO_ROLES:
        if name in known:
            continue
        if not sys.stdin.isatty():
            raise SystemExit("请在本机终端交互初始化模拟密码")
        first = getpass(f"{name} 的模拟密码（12 至 128 位）：")
        if not 12 <= len(first) <= 128 or not first.strip() or first != getpass("再次输入："):
            raise SystemExit("密码无效或不一致，本次没有写入账户")
        passwords[name] = first
    if passwords:
        provision(path, passwords)
    print("模拟账户已就绪，保留已有密码及授权")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["init-db", "init", "mcp"])
    parser.add_argument("--user", choices=["U1", "U2"], default="U1")
    parser.add_argument("--batch", default="B001")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--submit", action="store_true")
    mode.add_argument("--status")
    mode.add_argument("--recover")
    args = parser.parse_args()
    if args.command != "mcp":
        prepare(SERVICE_DB)
        if args.command == "init":
            accounts(SERVICE_DB)
        return
    from scripts import review_host
    if args.recover:
        print(review_host.recover(SERVICE_DB, args.user, args.recover))
        return
    asyncio.run(review_host.demo(SERVICE_DB, args.user, args.batch,
                           review_host.terminal if args.submit else None, args.status))


if __name__ == "__main__":
    main()
