"""inkgrind-03 · 分散釜湿重写口：甲径事务闸 + 乙径影子草稿袋 + 原子升正。

两条写径严格分离，**禁止混用**：

- 甲径 :func:`register_formal_feed`（正式账写口 ``POST /api/kettles/{no}/feed`）
  投料湿重与对中回执校验/通道占用/批次绑定在同一个 ``BEGIN IMMEDIATE``
  事务内成立。釜未对中（灯灭 / 销钉未到位 / 偏心超容差）时直接抛
  :class:`KettleAlignError` 并回滚，正式湿重分录 ``feed_registrations`` 零增。
- 乙径 :func:`create_feed_draft`（影子草稿袋 ``feed_drafts``）
  未对中的湿重只进草稿袋，克数带「未对中」字样，绝不写正式账、不占通道；
  :func:`promote_draft` 在对中回执有效且班次印章匹配时，于同一事务内把草稿
  原子升正为正式分录。

并发安全：进程内写锁串行化关键区，事务内重读 + 通道条件更新（``rowcount``
校验）兜底 TOCTOU 与同通道双抢；跨进程由 SQLite ``BEGIN IMMEDIATE`` 写锁兜底。

清洗完成（wash_gate）与粘度读数（viscosity_desk）都不触碰 ``aligned`` /
``pin_seated`` / 偏心量 / 对中回执，因此不可能在这里顶替对中。
"""

from __future__ import annotations

import secrets
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any

from backend.auth_session import shift_stamp_for_user
from backend.cut_stubs.dual_feed_race import DualFeedRaceError, assert_single_channel_feed
from backend.cut_stubs.dual_grind_kettle_claim import (
    KettleClaimError,
    assert_kettle_not_double_claimed,
)
from backend.cut_stubs.feed_solvent_same_pen import (
    SamePenAlignError,
    assert_wet_and_solvent_same_pen,
)
from backend.cut_stubs.kettle_align_feed import KettleAlignError, assert_kettle_aligned_for_feed
from backend.sqlite_boot import Database, fetch_all, fetch_one

#: 刮刀偏心量允许上限（mm）；超过即视为未对中，湿重格保持横线、草稿不得升正。
ALIGN_ECCENTRICITY_TOL_MM = 0.5

#: 串行化本进程内所有湿重写事务（甲登记 / 乙草稿 / 升正 / 对中回执）。
WRITE_LOCK = threading.RLock()


class FeedNotFoundError(RuntimeError):
    """釜或批次不存在（路由映射 404）。"""


class DraftNotFoundError(RuntimeError):
    """影子草稿不存在（路由映射 404）。"""


class DraftAlreadyPromotedError(RuntimeError):
    """草稿已升正，重复升正被拒（路由映射 409）。"""


class ShiftStampError(RuntimeError):
    """班次印章互不补记（路由映射 403）。"""


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _business_no(prefix: str, kettle_no: int) -> str:
    stamp = datetime.now(timezone.utc).strftime("%m%d%H%M%S")
    return f"{prefix}-K{kettle_no}-{stamp}-{secrets.token_hex(2)}"


def _begin_immediate(conn: sqlite3.Connection) -> None:
    """开启立即写事务；兼容 sqlite3 遗留隔离模式下已隐式开事务的情况。"""
    try:
        conn.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:  # pragma: no cover - 防御性
        if "within a transaction" not in str(exc):
            raise


def alignment_valid(kettle: dict[str, Any]) -> bool:
    """对中回执是否有效：灯亮 + 销钉插到位 + 偏心量在容差内。"""
    if not kettle.get("aligned"):
        return False
    if not kettle.get("pin_seated"):
        return False
    ecc = kettle.get("eccentricity_mm")
    if ecc is None:
        return False
    try:
        return float(ecc) <= ALIGN_ECCENTRICITY_TOL_MM
    except (TypeError, ValueError):
        return False


def kettle_dict(row: dict[str, Any] | None) -> dict[str, Any]:
    """分散釜对外视图（布尔字段强转，供 JSON 与前端直接使用）。"""
    if not row:
        return {}
    keys = row.keys()
    return {
        "kettle_no": row["kettle_no"],
        "label": row["label"],
        "aligned": bool(row["aligned"]),
        "occupied_lot_id": row["occupied_lot_id"],
        "channel_a_open": bool(row["channel_a_open"]),
        "channel_b_open": bool(row["channel_b_open"]),
        "solvent_valve_ok": bool(row["solvent_valve_ok"]),
        "last_wash_hue": row["last_wash_hue"],
        "wash_complete": bool(row["wash_complete"]),
        "pin_seated": bool(row["pin_seated"]) if "pin_seated" in keys else False,
        "eccentricity_mm": row["eccentricity_mm"] if "eccentricity_mm" in keys else None,
        "latest_receipt_id": row["latest_receipt_id"]
        if "latest_receipt_id" in keys
        else None,
    }


def receipt_dict(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    data = dict(row)
    data["aligned"] = bool(row["aligned"])
    data["pin_seated"] = bool(row["pin_seated"])
    data["tolerance_mm"] = float(row["tolerance_mm"]) if row["tolerance_mm"] is not None else ALIGN_ECCENTRICITY_TOL_MM
    return data


def formal_feed_dict(row: dict[str, Any] | None) -> dict[str, Any] | None:
    """正式湿重分录视图：所有落入 feed_registrations 的行一律是已入账。"""
    if not row:
        return None
    data = dict(row)
    data["account_status"] = "已入账"
    return data


def draft_dict(row: dict[str, Any] | None) -> dict[str, Any] | None:
    """影子草稿视图：未对中草稿的克数必须带「未对中」字样。"""
    if not row:
        return None
    data = dict(row)
    wet = float(row["wet_weight_g"])
    state = row.get("alignment_state") or "未对中"
    data["marked_unaligned"] = bool(row.get("marked_unaligned", 1))
    data["alignment_state"] = state
    if state == "已升正":
        data["wet_label"] = f"{wet:.1f}g（已升正并入湿重账）"
    else:
        data["wet_label"] = f"{wet:.1f}g（未对中·影子草稿袋）"
    return data


def get_latest_receipt(conn: sqlite3.Connection, kettle_no: int) -> dict[str, Any] | None:
    row = fetch_one(
        conn,
        "SELECT * FROM alignment_receipts WHERE kettle_no=? ORDER BY id DESC LIMIT 1",
        (kettle_no,),
    )
    return receipt_dict(row)


# ---------------------------------------------------------------------------
# 对中回执（点灯 / 销钉 / 偏心量的唯一结构化写口）
# ---------------------------------------------------------------------------


def record_alignment(
    db: Database,
    kettle_no: int,
    *,
    aligned: bool,
    pin_seated: bool | None,
    eccentricity_mm: float | None,
    note: str,
    user: dict[str, Any],
) -> dict[str, Any]:
    """写入一份对中回执并更新釜的对中灯/销钉/偏心量（同一事务）。"""
    with WRITE_LOCK:
        conn = db.conn
        _begin_immediate(conn)
        try:
            kettle = fetch_one(conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,))
            if not kettle:
                raise FeedNotFoundError(f"釜 {kettle_no} 不存在")
            eff_pin = bool(aligned) if pin_seated is None else bool(pin_seated)
            eff_ecc = eccentricity_mm if eccentricity_mm is not None else kettle["eccentricity_mm"]
            ts = now_iso()
            stamp = shift_stamp_for_user(user)
            receipt_no = _business_no("AR", kettle_no)
            cur = conn.execute(
                """
                INSERT INTO alignment_receipts(
                    receipt_no,kettle_no,aligned,pin_seated,eccentricity_mm,tolerance_mm,
                    actor_user_id,actor_name,shift_stamp,note,created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    receipt_no,
                    kettle_no,
                    1 if aligned else 0,
                    1 if eff_pin else 0,
                    eff_ecc,
                    ALIGN_ECCENTRICITY_TOL_MM,
                    user.get("id"),
                    user.get("display_name"),
                    stamp,
                    note or "",
                    ts,
                ),
            )
            receipt_id = cur.lastrowid
            conn.execute(
                """
                UPDATE kettle_units
                SET aligned=?, pin_seated=?, eccentricity_mm=?, latest_receipt_id=?
                WHERE kettle_no=?
                """,
                (1 if aligned else 0, 1 if eff_pin else 0, eff_ecc, receipt_id, kettle_no),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    receipt = receipt_dict(
        fetch_one(db.conn, "SELECT * FROM alignment_receipts WHERE id=?", (receipt_id,))
    )
    kettle_view = kettle_dict(
        fetch_one(db.conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,))
    )
    return {"kettle": kettle_view, "receipt": receipt}


# ---------------------------------------------------------------------------
# 甲径：正式湿重登记（未对中 → 零增）
# ---------------------------------------------------------------------------


def register_formal_feed(db: Database, kettle_no: int, body: Any, user: dict[str, Any]) -> dict[str, Any]:
    with WRITE_LOCK:
        conn = db.conn
        _begin_immediate(conn)
        feed_id = 0
        try:
            kettle = fetch_one(conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,))
            if not kettle:
                raise FeedNotFoundError(f"釜 {kettle_no} 不存在")
            lot = fetch_one(conn, "SELECT * FROM ink_lots WHERE id=?", (body.lot_id,))
            if not lot:
                raise FeedNotFoundError(f"批次 {body.lot_id} 不存在")

            # 甲径对中闸：未对中在此抛错 → 回滚 → 正式湿重行零增
            assert_kettle_aligned_for_feed(kettle)
            assert_single_channel_feed(kettle, body.channel)
            assert_wet_and_solvent_same_pen(
                body.wet_weight_g, body.solvent_reduction_g, body.same_pen_aligned
            )
            assert_kettle_not_double_claimed(kettle, body.lot_id)

            ch = body.channel.upper()
            ch_field = "channel_a_open" if ch == "A" else "channel_b_open"
            ts = now_iso()
            stamp = shift_stamp_for_user(user)

            # 原子通道占用：条件更新 + rowcount 校验，竞用落败方在此回滚
            claim = conn.execute(
                f"UPDATE kettle_units SET {ch_field}=0, occupied_lot_id=? "
                f"WHERE kettle_no=? AND {ch_field}=1",
                (body.lot_id, kettle_no),
            )
            if claim.rowcount != 1:
                raise DualFeedRaceError(
                    f"釜 {kettle_no} 的 {ch} 路已被占用，禁止重复登记"
                )

            cur = conn.execute(
                """
                INSERT INTO feed_registrations(
                    kettle_no,lot_id,channel,wet_weight_g,solvent_reduction_g,recorded_at,
                    same_pen_aligned,shift_stamp,actor_user_id,actor_name,
                    alignment_receipt_id,draft_id
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    kettle_no,
                    body.lot_id,
                    ch,
                    body.wet_weight_g,
                    body.solvent_reduction_g,
                    ts,
                    1 if body.same_pen_aligned else 0,
                    stamp,
                    user.get("id"),
                    user.get("display_name"),
                    kettle["latest_receipt_id"],
                    None,
                ),
            )
            feed_id = cur.lastrowid
            conn.execute(
                "UPDATE ink_lots SET kettle_no=?, updated_at=? WHERE id=?",
                (kettle_no, ts, body.lot_id),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    feed = formal_feed_dict(
        fetch_one(db.conn, "SELECT * FROM feed_registrations WHERE id=?", (feed_id,))
    )
    kettle_row = fetch_one(db.conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,))
    return {
        "status": "recorded",
        "feed": feed,
        "kettle": kettle_dict(kettle_row),
        "receipt": get_latest_receipt(db.conn, kettle_no),
    }


# ---------------------------------------------------------------------------
# 乙径：影子草稿袋（未对中湿重只进袋，不进正式账）
# ---------------------------------------------------------------------------


def create_feed_draft(db: Database, kettle_no: int, body: Any, user: dict[str, Any]) -> dict[str, Any]:
    with WRITE_LOCK:
        conn = db.conn
        _begin_immediate(conn)
        draft_id = 0
        try:
            kettle = fetch_one(conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,))
            if not kettle:
                raise FeedNotFoundError(f"釜 {kettle_no} 不存在")
            lot = fetch_one(conn, "SELECT * FROM ink_lots WHERE id=?", (body.lot_id,))
            if not lot:
                raise FeedNotFoundError(f"批次 {body.lot_id} 不存在")
            assert_wet_and_solvent_same_pen(
                body.wet_weight_g, body.solvent_reduction_g, body.same_pen_aligned
            )

            ts = now_iso()
            stamp = shift_stamp_for_user(user)
            state = "未对中" if not alignment_valid(kettle) else "已对中待升正"
            draft_no = _business_no("FD", kettle_no)
            ch = body.channel.upper()
            cur = conn.execute(
                """
                INSERT INTO feed_drafts(
                    draft_no,kettle_no,lot_id,channel,wet_weight_g,solvent_reduction_g,
                    same_pen_aligned,marked_unaligned,alignment_state,eccentricity_mm,pin_seated,
                    shift_stamp,created_by_user_id,created_by_name,note,created_at,updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    draft_no,
                    kettle_no,
                    body.lot_id,
                    ch,
                    body.wet_weight_g,
                    body.solvent_reduction_g,
                    1 if body.same_pen_aligned else 0,
                    1,
                    state,
                    kettle["eccentricity_mm"],
                    1 if kettle["pin_seated"] else 0,
                    stamp,
                    user.get("id"),
                    user.get("display_name"),
                    getattr(body, "note", "") or "",
                    ts,
                    ts,
                ),
            )
            draft_id = cur.lastrowid
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    draft = draft_dict(
        fetch_one(db.conn, "SELECT * FROM feed_drafts WHERE id=?", (draft_id,))
    )
    kettle_view = kettle_dict(
        fetch_one(db.conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (kettle_no,))
    )
    return {"status": "draft_unaligned" if draft["alignment_state"] == "未对中" else "draft_pending",
            "draft": draft, "kettle": kettle_view}


def list_feed_drafts(
    db: Database,
    *,
    kettle_no: int | None = None,
    lot_id: int | None = None,
    state: str | None = None,
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM feed_drafts WHERE 1=1"
    params: list[Any] = []
    if kettle_no is not None:
        sql += " AND kettle_no=?"
        params.append(kettle_no)
    if lot_id is not None:
        sql += " AND lot_id=?"
        params.append(lot_id)
    if state:
        sql += " AND alignment_state=?"
        params.append(state)
    sql += " ORDER BY id DESC LIMIT 200"
    return [draft_dict(r) for r in fetch_all(db.conn, sql, params)]


# ---------------------------------------------------------------------------
# 乙径升正：对中有效 + 班次匹配 → 原子转入正式湿重账
# ---------------------------------------------------------------------------


def promote_draft(db: Database, draft_id: int, user: dict[str, Any]) -> dict[str, Any]:
    with WRITE_LOCK:
        conn = db.conn
        _begin_immediate(conn)
        feed_id = 0
        try:
            draft = fetch_one(conn, "SELECT * FROM feed_drafts WHERE id=?", (draft_id,))
            if not draft:
                raise DraftNotFoundError(f"草稿 {draft_id} 不存在")
            if draft["alignment_state"] == "已升正" or draft["promoted_feed_id"]:
                raise DraftAlreadyPromotedError(
                    f"草稿 {draft['draft_no']} 已升正，禁止重复入账"
                )

            # 班次印章隔离优先：白班令牌不得补记夜班湿重，反之亦然
            current_stamp = shift_stamp_for_user(user)
            if draft["shift_stamp"] != current_stamp:
                raise ShiftStampError(
                    f"{current_stamp}印章不得补记{draft['shift_stamp']}湿重"
                    f"（草稿 {draft['draft_no']} 属{draft['shift_stamp']}）"
                )

            kettle = fetch_one(
                conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (draft["kettle_no"],)
            )
            if not kettle:
                raise FeedNotFoundError(f"釜 {draft['kettle_no']} 不存在")
            # 升正前置：对中灯亮 + 销钉到位 + 偏心合格（清洗/粘度读数不算）
            if not alignment_valid(kettle):
                raise KettleAlignError(
                    f"分散釜 {kettle['kettle_no']} 对中回执无效"
                    "（对中灯灭/销钉未到位/偏心超容差），草稿不得升正"
                )
            lot = fetch_one(conn, "SELECT * FROM ink_lots WHERE id=?", (draft["lot_id"],))
            if not lot:
                raise FeedNotFoundError(f"批次 {draft['lot_id']} 不存在")

            ch = draft["channel"]
            ch_field = "channel_a_open" if ch == "A" else "channel_b_open"
            claim = conn.execute(
                f"UPDATE kettle_units SET {ch_field}=0, occupied_lot_id=? "
                f"WHERE kettle_no=? AND {ch_field}=1",
                (draft["lot_id"], draft["kettle_no"]),
            )
            if claim.rowcount != 1:
                raise DualFeedRaceError(
                    f"釜 {draft['kettle_no']} 的 {ch} 路已被占用，升正登记失败"
                )

            ts = now_iso()
            cur = conn.execute(
                """
                INSERT INTO feed_registrations(
                    kettle_no,lot_id,channel,wet_weight_g,solvent_reduction_g,recorded_at,
                    same_pen_aligned,shift_stamp,actor_user_id,actor_name,
                    alignment_receipt_id,draft_id
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    draft["kettle_no"],
                    draft["lot_id"],
                    ch,
                    draft["wet_weight_g"],
                    draft["solvent_reduction_g"],
                    ts,
                    draft["same_pen_aligned"],
                    draft["shift_stamp"],  # 保留草稿产生时的夜班印章，不被升正会话改写
                    user.get("id"),
                    user.get("display_name"),
                    kettle["latest_receipt_id"],
                    draft["id"],
                ),
            )
            feed_id = cur.lastrowid
            conn.execute(
                "UPDATE ink_lots SET kettle_no=?, updated_at=? WHERE id=?",
                (draft["kettle_no"], ts, draft["lot_id"]),
            )
            conn.execute(
                """
                UPDATE feed_drafts
                SET alignment_state='已升正', promoted_feed_id=?, promoted_at=?,
                    promoted_by_user_id=?, promoted_by_name=?, updated_at=?
                WHERE id=?
                """,
                (feed_id, ts, user.get("id"), user.get("display_name"), ts, draft_id),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    draft_row = fetch_one(db.conn, "SELECT * FROM feed_drafts WHERE id=?", (draft_id,))
    feed_row = fetch_one(db.conn, "SELECT * FROM feed_registrations WHERE id=?", (feed_id,))
    kettle_row = fetch_one(
        db.conn, "SELECT * FROM kettle_units WHERE kettle_no=?", (draft_row["kettle_no"],)
    )
    return {
        "status": "promoted",
        "draft": draft_dict(draft_row),
        "formal_feed": formal_feed_dict(feed_row),
        "kettle": kettle_dict(kettle_row),
    }


def board_weight_accounting(conn: sqlite3.Connection, lot_id: int) -> dict[str, Any]:
    """研磨看板服务的湿重入账口径：正式账与影子草稿严格分列。"""
    formal = fetch_one(
        conn,
        "SELECT COALESCE(SUM(wet_weight_g),0) AS wet, COUNT(*) AS c "
        "FROM feed_registrations WHERE lot_id=?",
        (lot_id,),
    )
    pending = fetch_one(
        conn,
        "SELECT COALESCE(SUM(wet_weight_g),0) AS wet, COUNT(*) AS c "
        "FROM feed_drafts WHERE lot_id=? AND alignment_state='未对中'",
        (lot_id,),
    )
    formal_wet = float(formal["wet"]) if formal else 0.0
    formal_count = int(formal["c"]) if formal else 0
    draft_wet = float(pending["wet"]) if pending else 0.0
    draft_count = int(pending["c"]) if pending else 0
    return {
        "formal_wet_g": round(formal_wet, 3),
        "draft_wet_g": round(draft_wet, 3),
        "formal_feed_count": formal_count,
        "draft_pending_count": draft_count,
        "status": "已入账" if formal_count > 0 else "未入账",
    }
