"""HTTP 认证。MCP 进程不导入此模块，也不读取密钥。"""
import secrets
from functools import lru_cache
from time import time
from typing import Literal

import jwt
from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError
from pydantic import BaseModel

from app.database import connection, run_write

ISSUER = "expense-day05"
AUDIENCE = "expense-http"
TTL = 900
HASHER = PasswordHasher(type=Type.ID)
DEMO_ROLES = {"U1": "EMPLOYEE", "U2": "EMPLOYEE", "F1": "FINANCE", "F2": "FINANCE"}


class Problem(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


class Actor(BaseModel):
    account_id: str
    role: Literal["EMPLOYEE", "FINANCE"]


def provision(path, passwords):
    """只补缺失账户，重复执行不重置密码或已撤销的权限。"""
    if any(name not in DEMO_ROLES or not 12 <= len(value) <= 128 or not value.strip()
           for name, value in passwords.items()):
        raise ValueError("模拟密码需 12 至 128 个字符")
    hashes = {name: HASHER.hash(value) for name, value in passwords.items()}

    def insert(db):
        for name, digest in hashes.items():
            created = db.execute("""
                INSERT INTO accounts(account_id,password_hash,role) VALUES (?,?,?)
                ON CONFLICT(account_id) DO NOTHING
            """, (name, digest, DEMO_ROLES[name]))
            if created.rowcount and name in ("F1", "F2"):
                db.execute("INSERT INTO finance_scope VALUES (?,?)", (name, {"F1": "U1", "F2": "U2"}[name]))

    run_write(path, insert)


@lru_cache(maxsize=1)
def _dummy():
    return HASHER.hash(secrets.token_urlsafe(32))


def login(path, secret, username, password):
    with connection(path) as db:
        row = db.execute("SELECT password_hash,enabled FROM accounts WHERE account_id=?",
                         (username,)).fetchone()
    try:
        HASHER.verify(row[0] if row else _dummy(), password)
    except (VerificationError, InvalidHashError):
        raise Problem(401, "INVALID_LOGIN") from None
    if not row or not row[1]:
        raise Problem(401, "INVALID_LOGIN")
    now = int(time())
    return jwt.encode(dict(sub=username, iat=now, exp=now+TTL, iss=ISSUER, aud=AUDIENCE),
                      secret, algorithm="HS256")


def subject(secret, token):
    try:
        data = jwt.decode(token, secret, algorithms=["HS256"], audience=AUDIENCE, issuer=ISSUER,
                          options={"require": ["sub", "iat", "exp", "iss", "aud"], "strict_aud": True})
        if (not isinstance(data["sub"], str) or not data["sub"].strip()
                or type(data["iat"]) is not int or type(data["exp"]) is not int
                or not 0 < data["exp"] - data["iat"] <= TTL):
            raise ValueError
        return data["sub"]
    except (jwt.InvalidTokenError, ValueError, TypeError, OverflowError):
        raise Problem(401, "INVALID_TOKEN") from None


def active(db, account_id, required=None):
    row = db.execute("SELECT role FROM accounts WHERE account_id=? AND enabled=1",
                     (account_id,)).fetchone()
    if not row:
        raise Problem(401, "INVALID_TOKEN")
    if required and row[0] != required:
        raise Problem(403, "FORBIDDEN")
    return Actor(account_id=account_id, role=row[0])
