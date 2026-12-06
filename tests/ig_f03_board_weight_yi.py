"""inkgrind-03 · 乙径红测：影子草稿袋与研磨看板入账显示。

乙写法（本文件口径）：釜丙未对中时，投料条上的湿重只进**影子草稿袋**
（``feed_drafts``），草稿克数必须带「未对中」字样；草稿不进正式湿重账
（``feed_registrations``），不出现在批次「最近投料」正式列表里；
研磨看板对这笔湿重只能显示「未入账」，不得把草稿克数抄成已入账。

对中灯重新亮起（销钉插到位、偏心量回到容差内）后，夜班会话可把草稿
**原子升正**并入湿重账；升正后看板才转为「已入账」。

硬性隔离：
- 白班令牌（day01）不得补记/升正夜班湿重（夜班印章与白班印章不得互相补记）；
- 这笔草稿不得生出色样比对卡，不得把釜丙批次推进调度可售队列；
- 清洗完成 / 粘度读数不得作为升正依据（见甲文件与本文件升正前置断言）。

首次运行必须为红；实现完成后必须全绿。
"""

from __future__ import annotations

import pytest

KETTLE_C = 3
NIGHT = ("mixer01", "mixer01")  # 研磨员一号 · 夜班
DAY = ("day01", "day01")  # 白班研磨员


def _login(client, username: str, password: str) -> dict[str, str]:
    res = client.post("/api/auth/login", json={"username": username, "password": password})
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['token']}"}


@pytest.fixture()
def night_headers(client):
    return _login(client, *NIGHT)


@pytest.fixture()
def day_headers(client):
    return _login(client, *DAY)


def _create_lot(client, headers, code: str, hue: str = "夜磨紫罗兰") -> int:
    res = client.post(
        "/api/lots",
        headers=headers,
        json={
            "lot_code": code,
            "hue_name": hue,
            "kettle_no": KETTLE_C,
            "trial_batch": False,
            "notes": "inkgrind-03 夜班投料条湿重",
        },
    )
    assert res.status_code == 200, res.text
    return res.json()["id"]


def _scalar(sql: str, params: tuple = ()):
    from backend.sqlite_boot import get_database

    row = get_database().conn.execute(sql, tuple(params)).fetchone()
    return row[0] if row is not None else None


def _draft_payload(lot_id: int, wet: float = 132.0, channel: str = "A") -> dict:
    return {
        "lot_id": lot_id,
        "channel": channel,
        "wet_weight_g": wet,
        "solvent_reduction_g": 6.5,
        "same_pen_aligned": True,
        "note": "投料条湿重 132.0g；釜丙对中灯灭、销钉未到位",
    }


def _create_draft(client, headers, lot_id: int, wet: float = 132.0) -> dict:
    res = client.post(
        f"/api/kettles/{KETTLE_C}/feed-drafts",
        headers=headers,
        json=_draft_payload(lot_id, wet=wet),
    )
    assert res.status_code in (200, 201), res.text
    body = res.json()
    assert body["status"] == "draft_unaligned"
    return body["draft"]


def _find_card(board: dict, lot_id: int) -> dict:
    for col in board["columns"]:
        for card in col["cards"]:
            if card["id"] == lot_id:
                return card
    raise AssertionError(f"批次 {lot_id} 不在看板上")


# ---------------------------------------------------------------------------
# 1. 乙径入口：未对中湿重进影子草稿袋，带未对中字样，正式账零增
# ---------------------------------------------------------------------------


def test_yi_unaligned_wet_goes_to_shadow_draft_bag_marked_unaligned(
    client, night_headers
):
    lot_id = _create_lot(client, night_headers, "IG-F03-YI-01")
    draft = _create_draft(client, night_headers, lot_id, wet=132.0)

    assert draft["draft_no"]
    assert abs(float(draft["wet_weight_g"]) - 132.0) < 1e-9
    assert draft["alignment_state"] == "未对中"
    assert draft["marked_unaligned"] is True
    assert "未对中" in draft["wet_label"]  # 草稿克数必须带未对中字样
    assert draft["shift_stamp"] == "夜班"
    assert draft["created_by_name"] == "研磨员一号"

    # 草稿袋读口（分散釜详情）能看到这笔，且克数与未对中标注在一起
    detail = client.get(f"/api/kettles/{KETTLE_C}", headers=night_headers).json()
    bag = detail["draft_bag"]
    assert any(
        d["draft_no"] == draft["draft_no"]
        and abs(float(d["wet_weight_g"]) - 132.0) < 1e-9
        and "未对中" in d.get("wet_label", "")
        for d in bag
    )

    # 正式湿重账仍然零增
    assert (
        _scalar(
            "SELECT COUNT(*) FROM feed_registrations WHERE kettle_no=?", (KETTLE_C,)
        )
        == 0
    )


# ---------------------------------------------------------------------------
# 2. 研磨看板服务口径：草稿不进最近投料，入账状态=未入账
# ---------------------------------------------------------------------------


def test_yi_board_shows_draft_as_not_accounted_and_keeps_it_out_of_recent_feeds(
    client, night_headers
):
    lot_id = _create_lot(client, night_headers, "IG-F03-YI-02")
    draft = _create_draft(client, night_headers, lot_id, wet=132.0)

    board = client.get("/api/board", headers=night_headers).json()
    card = _find_card(board, lot_id)

    # 最近投料（正式分录）里不出现这笔草稿
    assert card["recent_feeds"] == []
    assert all(abs(float(f["wet_weight_g"]) - 132.0) > 1e-9 for f in card["recent_feeds"])

    # 看板服务另开草稿口径
    assert len(card["draft_feeds"]) == 1
    df = card["draft_feeds"][0]
    assert df["id"] == draft["id"]
    assert abs(float(df["wet_weight_g"]) - 132.0) < 1e-9
    assert df["alignment_state"] == "未对中"

    wa = card["weight_accounting"]
    assert wa["status"] == "未入账"
    assert wa["formal_wet_g"] == 0.0
    assert wa["draft_wet_g"] == 132.0
    assert wa["draft_pending_count"] == 1

    # 批次详情抽屉同口径
    lot_card = client.get(f"/api/lots/{lot_id}", headers=night_headers).json()
    assert lot_card["recent_feeds"] == []
    assert lot_card["weight_accounting"]["status"] == "未入账"
    assert len(lot_card["draft_feeds"]) == 1

    # 草稿列表口可按批次查到
    listed = client.get(
        "/api/feed-drafts", headers=night_headers, params={"lot_id": lot_id}
    ).json()["drafts"]
    assert len(listed) == 1
    assert listed[0]["draft_no"] == draft["draft_no"]


# ---------------------------------------------------------------------------
# 3. 这笔湿重不得生出色样比对卡，不得推进调度可售
# ---------------------------------------------------------------------------


def test_yi_draft_creates_no_swatch_card_and_does_not_advance_dispatch(
    client, night_headers
):
    lot_id = _create_lot(client, night_headers, "IG-F03-YI-03")
    _create_draft(client, night_headers, lot_id, wet=121.5)

    lot_card = client.get(f"/api/lots/{lot_id}", headers=night_headers).json()
    assert lot_card["swatch"] is None  # 没有因为这笔湿重生出比对卡
    assert lot_card["swatch_compared"] is False
    assert lot_card["board_column"] == "研磨中"  # 批次没有被推进

    queue = client.get("/api/dispatch/queue", headers=night_headers).json()["queue"]
    assert all(item["lot_id"] != lot_id for item in queue)  # 调度队列没有釜丙批次
    slot = _scalar(
        "SELECT schedulable FROM dispatch_slots WHERE lot_id=?", (lot_id,)
    )
    assert slot == 0


# ---------------------------------------------------------------------------
# 4. 班次印章隔离：白班令牌不能补记/升正夜班湿重
# ---------------------------------------------------------------------------


def test_yi_day_token_cannot_backfill_night_draft(client, night_headers, day_headers):
    lot_id = _create_lot(client, night_headers, "IG-F03-YI-DAY")
    draft = _create_draft(client, night_headers, lot_id, wet=150.0)

    # 白班令牌尝试把夜班草稿升正 → 403，且文案点明班次印章不得互补
    rp = client.post(
        f"/api/feed-drafts/{draft['id']}/promote", headers=day_headers
    )
    assert rp.status_code == 403, rp.text
    detail = rp.json()["detail"]
    assert "白班" in detail and "夜班" in detail

    # 草稿原样停在未对中，正式账零增
    listed = client.get(
        "/api/feed-drafts", headers=night_headers, params={"lot_id": lot_id}
    ).json()["drafts"]
    assert listed[0]["alignment_state"] == "未对中"
    assert (
        _scalar(
            "SELECT COUNT(*) FROM feed_registrations WHERE kettle_no=?", (KETTLE_C,)
        )
        == 0
    )

    # 白班令牌走正式甲口同样不能借「对中已否」补记这笔夜班湿重
    rf = client.post(
        f"/api/kettles/{KETTLE_C}/feed",
        headers=day_headers,
        json={
            "lot_id": lot_id,
            "channel": "A",
            "wet_weight_g": 150.0,
            "solvent_reduction_g": 7.0,
            "same_pen_aligned": True,
        },
    )
    # 釜丙仍未对中 → 对中闸先拒（422）；即便未来对中，班次隔离仍由升正口守住
    assert rf.status_code in (403, 422)
    assert (
        _scalar(
            "SELECT COUNT(*) FROM feed_registrations WHERE lot_id=?", (lot_id,)
        )
        == 0
    )


def test_yi_night_session_still_valid_for_night_grinder_one(client):
    """五页走查第 1 页：夜班研磨员一号的会话在新进程登录后仍然有效。"""
    headers = _login(client, *NIGHT)
    me = client.get("/api/auth/me", headers=headers)
    assert me.status_code == 200, me.text
    assert me.json()["username"] == "mixer01"
    assert me.json()["display_name"] == "研磨员一号"
    assert me.json()["shift"] == "night"
    assert me.json()["shift_label"] == "夜班"


# ---------------------------------------------------------------------------
# 5. 升正生命周期：灯灭时拒升；归中+销钉+偏心合格后夜班原子升正，看板转已入账
# ---------------------------------------------------------------------------


def test_yi_promote_blocked_while_light_off_then_night_atomic_promote(
    client, night_headers
):
    lot_id = _create_lot(client, night_headers, "IG-F03-YI-PROMO")
    draft = _create_draft(client, night_headers, lot_id, wet=132.0)

    # 对中灯仍灭 → 不许升正
    r0 = client.post(f"/api/feed-drafts/{draft['id']}/promote", headers=night_headers)
    assert r0.status_code == 422, r0.text
    assert "对中" in r0.json()["detail"]
    assert (
        _scalar(
            "SELECT COUNT(*) FROM feed_registrations WHERE kettle_no=?", (KETTLE_C,)
        )
        == 0
    )

    # 刮刀归中、销钉插到位、偏心量回到容差内 → 写对中回执、点灯
    ra = client.post(
        f"/api/kettles/{KETTLE_C}/align",
        headers=night_headers,
        json={
            "aligned": True,
            "pin_seated": True,
            "eccentricity_mm": 0.2,
            "note": "刮刀归中，销钉到位，允许讨论升正",
        },
    )
    assert ra.status_code == 200, ra.text
    receipt_id = ra.json()["receipt"]["id"]

    # 夜班会话原子升正
    rp = client.post(
        f"/api/feed-drafts/{draft['id']}/promote", headers=night_headers
    )
    assert rp.status_code == 200, rp.text
    promoted = rp.json()
    assert promoted["status"] == "promoted"
    ff = promoted["formal_feed"]
    assert abs(float(ff["wet_weight_g"]) - 132.0) < 1e-9
    assert ff["draft_id"] == draft["id"]
    assert ff["shift_stamp"] == "夜班"  # 夜班印章随草稿升正，不被会话改写
    assert ff["alignment_receipt_id"] == receipt_id

    # 草稿状态翻转
    listed = client.get(
        "/api/feed-drafts", headers=night_headers, params={"lot_id": lot_id}
    ).json()["drafts"]
    d_after = next(d for d in listed if d["id"] == draft["id"])
    assert d_after["alignment_state"] == "已升正"
    assert d_after["promoted_feed_id"] == ff["id"]

    # 看板转「已入账」，最近投料出现这笔克数
    lot_card = client.get(f"/api/lots/{lot_id}", headers=night_headers).json()
    wa = lot_card["weight_accounting"]
    assert wa["status"] == "已入账"
    assert wa["formal_wet_g"] == 132.0
    assert wa["draft_wet_g"] == 0.0
    assert len(lot_card["recent_feeds"]) == 1
    assert abs(float(lot_card["recent_feeds"][0]["wet_weight_g"]) - 132.0) < 1e-9
    assert lot_card["recent_feeds"][0]["account_status"] == "已入账"

    board = client.get("/api/board", headers=night_headers).json()
    card = _find_card(board, lot_id)
    assert card["weight_accounting"]["status"] == "已入账"
    assert len(card["recent_feeds"]) == 1

    # 正式账只有这一行（升正幂等：重复升正不得再增行）
    assert (
        _scalar(
            "SELECT COUNT(*) FROM feed_registrations WHERE kettle_no=?", (KETTLE_C,)
        )
        == 1
    )
    rp2 = client.post(
        f"/api/feed-drafts/{draft['id']}/promote", headers=night_headers
    )
    assert rp2.status_code in (409, 422)
    assert (
        _scalar(
            "SELECT COUNT(*) FROM feed_registrations WHERE kettle_no=?", (KETTLE_C,)
        )
        == 1
    )


@pytest.mark.parametrize(
    "align_payload",
    [
        {"aligned": True, "pin_seated": False, "eccentricity_mm": 0.2},  # 销钉没到位
        {"aligned": True, "pin_seated": True, "eccentricity_mm": 2.0},  # 偏心超容差
        {"aligned": False, "pin_seated": False, "eccentricity_mm": 1.6},  # 灯仍灭
    ],
)
def test_yi_promote_blocked_when_alignment_not_valid(client, night_headers, align_payload):
    lot_id = _create_lot(client, night_headers, f"IG-F03-YI-GATE-{align_payload['eccentricity_mm']}")
    draft = _create_draft(client, night_headers, lot_id, wet=118.0)

    ra = client.post(
        f"/api/kettles/{KETTLE_C}/align", headers=night_headers, json=align_payload
    )
    assert ra.status_code == 200, ra.text

    rp = client.post(
        f"/api/feed-drafts/{draft['id']}/promote", headers=night_headers
    )
    assert rp.status_code == 422, rp.text
    assert (
        _scalar(
            "SELECT COUNT(*) FROM feed_registrations WHERE kettle_no=?", (KETTLE_C,)
        )
        == 0
    )
    listed = client.get(
        "/api/feed-drafts", headers=night_headers, params={"lot_id": lot_id}
    ).json()["drafts"]
    assert listed[0]["alignment_state"] == "未对中"
