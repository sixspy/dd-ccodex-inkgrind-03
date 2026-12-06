"""分散釜投料与占用（inkgrind-03：对中闸与湿重写口）。

湿重写径有两条且严格分离，业务事务在 :mod:`backend.feed_service`：
- 甲径 ``POST /api/kettles/{no}/feed``：未对中即 422，正式湿重行零增；
- 乙径 ``POST /api/kettles/{no}/feed-drafts`` + ``POST /api/feed-drafts/{id}/promote``：
  未对中湿重进影子草稿袋，对中有效且班次匹配后原子升正。

``POST /api/kettles/{no}/align`` 是对中回执（灯/销钉/偏心量）的唯一结构化写口；
清洗完成与粘度读数均不写这里。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from backend import feed_service as fs
from backend.auth_session import require_user
from backend.cut_stubs.dual_feed_race import DualFeedRaceError
from backend.cut_stubs.dual_grind_kettle_claim import KettleClaimError
from backend.cut_stubs.feed_solvent_same_pen import SamePenAlignError
from backend.cut_stubs.kettle_align_feed import KettleAlignError
from backend.cut_stubs.solvent_valve_grind_timer import SolventValveTimerError, assert_valve_before_grind_timer
from backend.sqlite_boot import Database, fetch_all, fetch_one, get_database

router = APIRouter(tags=["kettles"])


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


# 兼容旧引用：kettle_dict 统一由 feed_service 提供（含 pin/ecc/receipt 字段）。
kettle_dict = fs.kettle_dict


_GATE_ERRORS = (KettleAlignError, DualFeedRaceError, SamePenAlignError, KettleClaimError)


def _raise_gate(exc: Exception) -> HTTPException:
    return HTTPException(status_code=422, detail=str(exc))


@router.get("/api/kettles")
def list_kettles(
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    rows = fetch_all(db.conn, "SELECT * FROM kettle_units ORDER BY kettle_no")
    kettles = []
    for row in rows:
        item = kettle_dict(row)
        wet = fetch_one(
            db.conn,
            "SELECT COALESCE(SUM(wet_weight_g),0) AS wet, COUNT(*) AS c "
            "FROM feed_registrations WHERE kettle_no=?",
            (row["kettle_no"],),
        )
        drafts = fetch_one(
            db.conn,
            "SELECT COUNT(*) AS c FROM feed_drafts WHERE kettle_no=? AND alignment_state='未对中'",
            (row["kettle_no"],),
        )
        item["formal_wet_g"] = round(float(wet["wet"]) if wet else 0.0, 3)
        item["formal_feed_count"] = int(wet["c"]) if wet else 0
        item["draft_pending_count"] = int(drafts["c"]) if drafts else 0
        kettles.append(item)
    return {"kettles": kettles}


@router.get("/api/kettles/{kettle_no}")
def get_kettle(
    kettle_no: int,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    row = fetch_one(db.conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,))
    if not row:
        raise HTTPException(status_code=404, detail="釜不存在")
    feeds = fetch_all(
        db.conn,
        "SELECT * FROM feed_registrations WHERE kettle_no=? ORDER BY id DESC LIMIT 10",
        (kettle_no,),
    )
    drafts = fs.list_feed_drafts(db, kettle_no=kettle_no)[:20]
    return {
        "kettle": kettle_dict(row),
        "recent_feeds": [fs.formal_feed_dict(f) for f in feeds],
        "draft_bag": drafts,
        "latest_receipt": fs.get_latest_receipt(db.conn, kettle_no),
    }


class FeedBody(BaseModel):
    lot_id: int
    channel: str = Field(pattern="^[ABab]$")
    wet_weight_g: float = Field(gt=0)
    solvent_reduction_g: float = Field(ge=0)
    same_pen_aligned: bool = True


class DraftBody(FeedBody):
    note: str = ""


@router.post("/api/kettles/{kettle_no}/feed")
def register_feed(
    kettle_no: int,
    body: FeedBody,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    try:
        return fs.register_formal_feed(db, kettle_no, body, user)
    except fs.FeedNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except _GATE_ERRORS as exc:
        raise _raise_gate(exc) from exc


@router.post("/api/kettles/{kettle_no}/feed-drafts", status_code=201)
def create_feed_draft(
    kettle_no: int,
    body: DraftBody,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    try:
        return fs.create_feed_draft(db, kettle_no, body, user)
    except fs.FeedNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SamePenAlignError as exc:
        raise _raise_gate(exc) from exc


@router.get("/api/feed-drafts")
def list_feed_drafts(
    kettle_no: int | None = Query(default=None),
    lot_id: int | None = Query(default=None),
    state: str | None = Query(default=None),
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    return {"drafts": fs.list_feed_drafts(db, kettle_no=kettle_no, lot_id=lot_id, state=state)}


@router.post("/api/feed-drafts/{draft_id}/promote")
def promote_feed_draft(
    draft_id: int,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    try:
        return fs.promote_draft(db, draft_id, user)
    except fs.DraftNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except fs.DraftAlreadyPromotedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except fs.ShiftStampError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (KettleAlignError, DualFeedRaceError, fs.FeedNotFoundError) as exc:
        raise _raise_gate(exc) from exc


class AlignBody(BaseModel):
    aligned: bool
    pin_seated: bool | None = None
    eccentricity_mm: float | None = Field(default=None, ge=0, le=20)
    note: str = ""


@router.post("/api/kettles/{kettle_no}/align")
def set_alignment(
    kettle_no: int,
    body: AlignBody,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    try:
        return fs.record_alignment(
            db,
            kettle_no,
            aligned=body.aligned,
            pin_seated=body.pin_seated,
            eccentricity_mm=body.eccentricity_mm,
            note=body.note,
            user=user,
        )
    except fs.FeedNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


class ValveBody(BaseModel):
    ok: bool


@router.post("/api/kettles/{kettle_no}/valve")
def set_valve(
    kettle_no: int,
    body: ValveBody,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    db.conn.execute(
        "UPDATE kettle_units SET solvent_valve_ok=? WHERE kettle_no=?",
        (1 if body.ok else 0, kettle_no),
    )
    db.conn.commit()
    row = fetch_one(db.conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,))
    return {"kettle": kettle_dict(row)}


@router.post("/api/kettles/{kettle_no}/grind-timer")
def start_grind_timer(
    kettle_no: int,
    lot_id: int,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    kettle = fetch_one(db.conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,))
    lot = fetch_one(db.conn, "SELECT * FROM ink_lots WHERE id=?", (lot_id,))
    if not kettle or not lot:
        raise HTTPException(status_code=404, detail="釜或批次不存在")
    try:
        assert_valve_before_grind_timer(kettle)
    except SolventValveTimerError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.conn.execute(
        "UPDATE ink_lots SET grind_timer_started=1, updated_at=? WHERE id=?",
        (_now(), lot_id),
    )
    db.conn.commit()
    return {"lot_id": lot_id, "grind_timer_started": True}


@router.post("/api/kettles/{kettle_no}/release-channel")
def release_channel(
    kettle_no: int,
    channel: str,
    user: dict[str, Any] = Depends(require_user),
    db: Database = Depends(get_database),
) -> dict[str, Any]:
    ch = channel.upper()
    field = "channel_a_open" if ch == "A" else "channel_b_open"
    db.conn.execute(f"UPDATE kettle_units SET {field}=1 WHERE kettle_no=?", (kettle_no,))
    db.conn.commit()
    row = fetch_one(db.conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,))
    return {"kettle": kettle_dict(row)}
