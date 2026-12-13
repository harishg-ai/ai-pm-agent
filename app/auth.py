"""Simple email + password sign-in with server-side sessions. Roles are enforced on every route."""
import hashlib
import hmac
import secrets
import time

from fastapi import Depends, HTTPException, Request

from .db import all_, one, run


def hash_password(pw: str) -> str:
    salt = secrets.token_hex(16)
    h = hashlib.scrypt(pw.encode(), salt=salt.encode(), n=2**14, r=8, p=1, dklen=32).hex()
    return f"{salt}:{h}"


def check_password(pw: str, stored: str) -> bool:
    try:
        salt, h = stored.split(":")
    except ValueError:
        return False
    got = hashlib.scrypt(pw.encode(), salt=salt.encode(), n=2**14, r=8, p=1, dklen=32).hex()
    return hmac.compare_digest(got, h)


def login(email: str, password: str) -> str | None:
    u = one("SELECT * FROM users WHERE lower(email)=lower(?)", email)
    if not u or not check_password(password, u["password_hash"]):
        return None
    token = secrets.token_hex(24)
    run("INSERT INTO sessions(token,user_id,expires_at) VALUES (?,?,?)", token, u["id"], time.time() + 7 * 86400)
    return token


def logout(token: str) -> None:
    run("DELETE FROM sessions WHERE token=?", token)


def current_user(request: Request) -> dict:
    token = request.cookies.get("pm_session") or request.headers.get("authorization", "").removeprefix("Bearer ") or None
    if not token:
        raise HTTPException(401, "Sign in required")
    s = one("SELECT * FROM sessions WHERE token=?", token)
    if not s or s["expires_at"] < time.time():
        raise HTTPException(401, "Session expired")
    u = one("SELECT id,email,name,role,jira_account_id,github_login,aliases FROM users WHERE id=?", s["user_id"])
    if not u:
        raise HTTPException(401, "Unknown user")
    u["token"] = token
    return u


def require_role(*roles: str):
    def dep(user: dict = Depends(current_user)) -> dict:
        if user["role"] not in roles:
            raise HTTPException(403, f"Only {'/'.join(roles)} can do this")
        return user
    return dep


def project_ids_for(user: dict) -> list[int]:
    if user["role"] == "admin":
        return [r["id"] for r in all_("SELECT id FROM projects")]
    return [r["project_id"] for r in all_("SELECT project_id FROM project_members WHERE user_id=?", user["id"])]


def check_project(user: dict, project_id: int) -> None:
    if int(project_id) not in project_ids_for(user):
        raise HTTPException(403, "No access to this project")
