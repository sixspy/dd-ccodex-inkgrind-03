"""登录与会话。"""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field

from backend.sqlite_boot import (
    Database,
    fetch_one,
    get_database,
    password_digest,
)

router = APIRouter(prefix="/api/auth", tags=["auth"])

SESSION_HOURS = 12

SHIFT_LABELS: dict[str, str] = {"night": "夜班", "day": "白班"}


def shift_label(shift: str | None) -> str:
    """班次代码 → 印章字样（缺省按夜班，兼容旧种子）。"""
    return SHIFT_LABELS.get(shift or "night", "夜班")


def shift_stamp_for_user(user: dict[str, Any]) -> str:
    """当前会话用户所持班次印章。白班令牌不得补记夜班湿重。"""
    return shift_label(user.get("shift"))


class LoginBody(BaseModel):
    username: str = Field(min_length=2, max_length=32)
    password: str = Field(min_length=2, max_length=64)


class SessionUser(BaseModel):
    id: int
    username: str
    display_name: str
    role: str


def _now() -> datetime:
    return datetime.now(timezone.utc)


def create_session(db: Database, user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    expires = (_now() + timedelta(hours=SESSION_HOURS)).replace(microsecond=0).isoformat()
    db.conn.execute(
        "INSERT INTO sessions(token,user_id,expires_at) VALUES(?,?,?)",
        (token, user_id, expires),
    )
    db.conn.commit()
    return token


def resolve_user(db: Database, authorization: str | None) -> dict[str, Any]:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="未登录")
    token = authorization.removeprefix("Bearer ").strip()
    row = fetch_one(
        db.conn,
        """
        SELECT u.id,u.username,u.display_name,u.role,u.shift,s.expires_at
        FROM sessions s JOIN users u ON u.id=s.user_id
        WHERE s.token=?
        """,
        (token,),
    )
    if not row:
        raise HTTPException(status_code=401, detail="会话无效")
    if row["expires_at"] < _now().replace(microsecond=0).isoformat():
        raise HTTPException(status_code=401, detail="会话已过期")
    return row


def require_user(
    authorization: str | None = Header(default=None),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    return resolve_user(db, authorization)


@router.post("/login")
def login(body: LoginBody, db: Database = Depends(get_database)) -> dict[str, Any]:
    user = fetch_one(
        db.conn,
        "SELECT id,username,display_name,role,password_hash,shift FROM users WHERE username=?",
        (body.username,),
    )
    if not user or user["password_hash"] != password_digest(body.password):
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    token = create_session(db, user["id"])
    return {
        "token": token,
        "user": {
            "id": user["id"],
            "username": user["username"],
            "display_name": user["display_name"],
            "role": user["role"],
            "shift": user.get("shift") or "night",
            "shift_label": shift_label(user.get("shift")),
        },
    }


@router.post("/logout")
def logout(
    user: dict[str, Any] = Depends(require_user),
    authorization: str | None = Header(default=None),
    db: Database = Depends(get_database),
) -> dict[str, str]:
    if authorization:
        token = authorization.removeprefix("Bearer ").strip()
        db.conn.execute("DELETE FROM sessions WHERE token=?", (token,))
        db.conn.commit()
    return {"status": "ok"}


@router.get("/me")
def me(user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
    return {
        "id": user["id"],
        "username": user["username"],
        "display_name": user["display_name"],
        "role": user["role"],
        "shift": user.get("shift") or "night",
        "shift_label": shift_label(user.get("shift")),
    }


def ensure_mixer_demo(db: Database) -> None:
    """保证演示账号存在。"""
    row = fetch_one(db.conn, "SELECT id FROM users WHERE username=?", ("mixer01",))
    if row:
        return
    db.conn.execute(
        """
        INSERT INTO users(username,password_hash,display_name,role,created_at)
        VALUES(?,?,?,?,datetime('now'))
        """,
        ("mixer01", password_digest("mixer01"), "研磨员一号", "operator"),
    )
    db.conn.commit()