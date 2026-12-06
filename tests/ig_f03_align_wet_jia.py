"""inkgrind-03 · 甲径红测：分散釜未对中禁记投料湿重。

场景编号 inkgrind-03：夜班试磨釜丙（kettle_no=3）对中灯灭着，
种子 ``aligned=false``、``wash_complete=false``、``last_wash_hue=紫罗兰``，
刮刀偏心量已在现场确认。湿重克数已写在投料条上。

甲写法（本文件口径）：投料湿重与对中回执写进同一数据库事务；
釜丙未对中时，正式湿重分录（``feed_registrations``）零增，
对中灯/销钉/偏心量状态不被投料写口改动，也不得产生对中回执。

旁路口径（必须守住）：
- 清洗完成（wash_gate）不能当作对中回执；
- 粘度读数（viscosity_desk）不能顶替对中；
- 白班令牌不能补记夜班湿重（班次印章隔离在 ig_f03_board_weight_yi 中覆盖）。

这些测试先于实现写入，首次运行必须为红；实现完成后必须全绿。
"""

from __future__ import annotations

import pytest

KETTLE_C = 3
NIGHT_USER = ("mixer01", "mixer01")  # 研磨员一号 · 夜班


def _login(client, username: str, password: str) -> dict[str, str]:
    res = client.post("/api/auth/login", json={"username": username, "password": password})
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['token']}"}


@pytest.fixture()
def night_headers(client):
    return _login(client, *NIGHT_USER)


def _create_night_lot(client, headers: dict[str, str], code: str, hue: str = "夜磨紫罗兰") -> int:
    res = client.post(
        "/api/lots",
        headers=headers,
        json={
            "lot_code": code,
            "hue_name": hue,
            "kettle_no": KETTLE_C,
            "trial_batch": False,
            "notes": "inkgrind-03 夜班试磨釜丙投料条",
        },
    )
    assert res.status_code == 200, res.text
    return res.json()["id"]


def _scalar(sql: str, params: tuple = ()):
    from backend.sqlite_boot import get_database

    row = get_database().conn.execute(sql, tuple(params)).fetchone()
    return row[0] if row is not None else None


def _feed_payload(lot_id: int, wet: float = 128.5, channel: str = "A") -> dict:
    return {
        "lot_id": lot_id,
        "channel": channel,
        "wet_weight_g": wet,
        "solvent_reduction_g": 4.0,
        "same_pen_aligned": True,
    }


# ---------------------------------------------------------------------------
# 0. 种子事实：釜丙对中灯灭、上一色紫罗兰、偏心量必须落在分散釜页数据里
# ---------------------------------------------------------------------------


def test_jia_seed_kettle_c_light_off_violet_history_and_eccentricity_recorded(
    client, night_headers
):
    res = client.get("/api/kettles", headers=night_headers)
    assert res.status_code == 200, res.text
    k3 = next(k for k in res.json()["kettles"] if k["kettle_no"] == KETTLE_C)

    assert k3["label"] == "试磨釜丙"
    assert k3["aligned"] is False  # 对中灯灭
    assert k3["wash_complete"] is False
    assert k3["last_wash_hue"] == "紫罗兰"  # 上一色

    # 偏心量必须记在分散釜页（结构化字段），不能只写在口头交接里
    assert "eccentricity_mm" in k3
    assert k3["eccentricity_mm"] is not None
    assert float(k3["eccentricity_mm"]) > 0.0
    assert "pin_seated" in k3
    assert k3["pin_seated"] is False  # 对中销钉没插到位


# ---------------------------------------------------------------------------
# 1. 甲径主断言：未对中投料 → 422，正式湿重行零增，釜状态不被改写
# ---------------------------------------------------------------------------


def test_jia_unaligned_feed_rejected_and_formal_wet_rows_zero(client, night_headers):
    lot_id = _create_night_lot(client, night_headers, "IG-F03-JIA-01")

    before = _scalar(
        "SELECT COUNT(*) FROM feed_registrations WHERE kettle_no=?", (KETTLE_C,)
    ) or 0

    res = client.post(
        f"/api/kettles/{KETTLE_C}/feed",
        headers=night_headers,
        json=_feed_payload(lot_id, wet=128.5),
    )
    assert res.status_code == 422, res.text
    assert "对中" in res.json()["detail"]

    after = _scalar(
        "SELECT COUNT(*) FROM feed_registrations WHERE kettle_no=?", (KETTLE_C,)
    ) or 0
    assert after == before == 0  # 正式湿重分录零增

    # 投料写口不得顺手改灯/通道/占用
    k = client.get(f"/api/kettles/{KETTLE_C}", headers=night_headers).json()["kettle"]
    assert k["aligned"] is False
    assert k.get("pin_seated", False) is False
    assert k["channel_a_open"] is True
    assert k["channel_b_open"] is True
    assert k["occupied_lot_id"] is None

    # 没有对中回执产生
    detail = client.get(f"/api/kettles/{KETTLE_C}", headers=night_headers).json()
    assert detail.get("latest_receipt") is None


def test_jia_unaligned_feed_does_not_add_row_for_its_lot(client, night_headers):
    lot_id = _create_night_lot(client, night_headers, "IG-F03-JIA-02")
    res = client.post(
        f"/api/kettles/{KETTLE_C}/feed",
        headers=night_headers,
        json=_feed_payload(lot_id, wet=96.0, channel="B"),
    )
    assert res.status_code == 422
    count = _scalar(
        "SELECT COUNT(*) FROM feed_registrations WHERE lot_id=?", (lot_id,)
    )
    assert count == 0


# ---------------------------------------------------------------------------
# 2. 甲径完整契约：对中回执（销钉+偏心量）与正式湿重同一事务链，带夜班印章
# ---------------------------------------------------------------------------


def test_jia_alignment_receipt_then_feed_is_one_chain_with_night_stamp(
    client, night_headers
):
    lot_id = _create_night_lot(client, night_headers, "IG-F03-JIA-03")

    ra = client.post(
        f"/api/kettles/{KETTLE_C}/align",
        headers=night_headers,
        json={
            "aligned": True,
            "pin_seated": True,
            "eccentricity_mm": 0.2,
            "note": "刮刀归中，对中销钉插到位",
        },
    )
    assert ra.status_code == 200, ra.text
    body = ra.json()
    receipt = body["receipt"]  # 新契约：对中回执
    assert receipt["receipt_no"]
    assert receipt["aligned"] in (True, 1)
    assert receipt["pin_seated"] is True
    assert abs(float(receipt["eccentricity_mm"]) - 0.2) < 1e-9
    assert receipt["shift_stamp"] == "夜班"
    assert receipt["actor_name"] == "研磨员一号"

    k = body["kettle"]
    assert k["aligned"] is True
    assert k["pin_seated"] is True
    assert abs(float(k["eccentricity_mm"]) - 0.2) < 1e-9
    assert k["latest_receipt_id"] == receipt["id"]

    rf = client.post(
        f"/api/kettles/{KETTLE_C}/feed",
        headers=night_headers,
        json=_feed_payload(lot_id, wet=120.0),
    )
    assert rf.status_code == 200, rf.text

    row = get_latest_feed(KETTLE_C)
    assert row is not None
    assert abs(float(row["wet_weight_g"]) - 120.0) < 1e-9
    assert row["shift_stamp"] == "夜班"  # 夜班印章落到正式分录
    assert row["actor_name"] == "研磨员一号"
    assert row["alignment_receipt_id"] == receipt["id"]  # 湿重挂在同一份对中回执上
    assert (
        _scalar(
            "SELECT COUNT(*) FROM feed_registrations WHERE kettle_no=?", (KETTLE_C,)
        )
        == 1
    )

    k2 = client.get(f"/api/kettles/{KETTLE_C}", headers=night_headers).json()["kettle"]
    assert k2["channel_a_open"] is False  # A 路被原子占用


def test_jia_negative_alignment_receipt_keeps_gate_closed(client, night_headers):
    lot_id = _create_night_lot(client, night_headers, "IG-F03-JIA-04")
    ra = client.post(
        f"/api/kettles/{KETTLE_C}/align",
        headers=night_headers,
        json={"aligned": False, "pin_seated": False, "eccentricity_mm": 1.7},
    )
    assert ra.status_code == 200, ra.text
    receipt = ra.json()["receipt"]
    assert receipt["aligned"] in (False, 0)
    assert receipt["shift_stamp"] == "夜班"

    rf = client.post(
        f"/api/kettles/{KETTLE_C}/feed",
        headers=night_headers,
        json=_feed_payload(lot_id, wet=110.0),
    )
    assert rf.status_code == 422
    assert (
        _scalar(
            "SELECT COUNT(*) FROM feed_registrations WHERE kettle_no=?", (KETTLE_C,)
        )
        == 0
    )


# ---------------------------------------------------------------------------
# 3. 旁路口径：清洗完成不得顶替对中回执
# ---------------------------------------------------------------------------


def test_jia_wash_complete_never_acts_as_alignment_receipt(client, night_headers):
    rw = client.post(
        "/api/wash/complete",
        headers=night_headers,
        json={"kettle_no": KETTLE_C, "passed": True},
    )
    assert rw.status_code == 200, rw.text
    assert rw.json()["wash_complete"] is True  # 清洗确实完成

    lot_id = _create_night_lot(client, night_headers, "IG-F03-JIA-WASH")
    rf = client.post(
        f"/api/kettles/{KETTLE_C}/feed",
        headers=night_headers,
        json=_feed_payload(lot_id, wet=130.0),
    )
    assert rf.status_code == 422
    assert "对中" in rf.json()["detail"]
    assert (
        _scalar(
            "SELECT COUNT(*) FROM feed_registrations WHERE kettle_no=?", (KETTLE_C,)
        )
        == 0
    )

    detail = client.get(f"/api/kettles/{KETTLE_C}", headers=night_headers).json()
    k = detail["kettle"]
    assert k["wash_complete"] is True  # 清洗状态保留
    assert k["aligned"] is False  # 对中灯依旧灭
    assert detail.get("latest_receipt") is None


# ---------------------------------------------------------------------------
# 4. 旁路口径：粘度读数不得顶替对中回执
# ---------------------------------------------------------------------------


def test_jia_viscosity_reading_never_acts_as_alignment(client, night_headers):
    lot_id = _create_night_lot(client, night_headers, "IG-F03-JIA-VISC")
    rv = client.post(
        "/api/viscosity/reading",
        headers=night_headers,
        json={
            "lot_id": lot_id,
            "reading_cp": 28.0,
            "instrument_online": True,
            "eye_substitute_flag": False,
        },
    )
    assert rv.status_code == 200, rv.text
    assert rv.json()["viscosity_pass"] is True  # 粘度合格也与对中无关

    rf = client.post(
        f"/api/kettles/{KETTLE_C}/feed",
        headers=night_headers,
        json=_feed_payload(lot_id, wet=131.0),
    )
    assert rf.status_code == 422
    assert (
        _scalar(
            "SELECT COUNT(*) FROM feed_registrations WHERE kettle_no=?", (KETTLE_C,)
        )
        == 0
    )
    k = client.get(f"/api/kettles/{KETTLE_C}", headers=night_headers).json()["kettle"]
    assert k["aligned"] is False


def get_latest_feed(kettle_no: int) -> dict | None:
    from backend.sqlite_boot import get_database

    row = get_database().conn.execute(
        "SELECT * FROM feed_registrations WHERE kettle_no=? ORDER BY id DESC LIMIT 1",
        (kettle_no,),
    ).fetchone()
    return dict(row) if row is not None else None
