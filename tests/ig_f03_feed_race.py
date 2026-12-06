"""inkgrind-03 · 争用红测：两名投料员同时对釜丙登记湿重。

通过在 pytest 进程内拉起**真实 uvicorn + HTTP**（而非 TestClient 串行调用），
用线程并发让两路请求同时打到釜丙（kettle_no=3，种子对中灯灭）：

1. 未对中时 A/B 两路同时送正式湿重 → 两路都必须被对中闸拒掉，正式行零增；
2. 归中后两名投料员抢同一通道 A → 原子占用保证恰好一路落正式行，另一路 422，
   绝不能「两路都落成正式行」（TOCTOU 假绿）；
3. 未对中时两路同时写影子草稿袋 → 两笔草稿都在袋中且均标未对中，正式账零增；
4. 同一笔草稿被两名夜班投料员同时升正 → 恰好一次升正成功，正式行只有一行。

首次运行必须为红；实现完成后必须全绿且可重复稳定通过。
"""

from __future__ import annotations

import os
import socket
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

KETTLE_C = 3


@pytest.fixture()
def race_env():
    """拉起一个带独立临时 SQLite 的真实 uvicorn 服务，返回 base_url 与 db 句柄。"""
    fd, db_path = tempfile.mkstemp(suffix=".sqlite3")
    os.close(fd)

    import backend.sqlite_boot as boot

    old_env = os.environ.get("INKGRIND_DB")
    os.environ["INKGRIND_DB"] = db_path
    boot._shared_db = None
    db = boot.Database(db_path)
    boot._shared_db = db

    from backend.main import app
    import uvicorn

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="ig-f03-race-uvicorn", daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    # uvicorn 0.32 的 Server.started 是布尔标志（startup 完成后置 True）
    deadline = time.time() + 20
    while not getattr(server, "started", False) and time.time() < deadline:
        time.sleep(0.05)
    with httpx.Client(base_url=base_url, timeout=10) as probe:
        for _ in range(60):
            try:
                if probe.get("/api/health").status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.1)

    try:
        yield {"base_url": base_url, "db": db, "db_path": db_path}
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        db.close()
        boot._shared_db = None
        if old_env is None:
            os.environ.pop("INKGRIND_DB", None)
        else:
            os.environ["INKGRIND_DB"] = old_env
        try:
            os.remove(db_path)
        except OSError:
            pass


def _headers(http: httpx.Client, username: str = "mixer01", password: str = "mixer01") -> dict[str, str]:
    r = http.post("/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _create_lot(http: httpx.Client, headers: dict[str, str], code: str) -> int:
    r = http.post(
        "/api/lots",
        headers=headers,
        json={"lot_code": code, "hue_name": "夜磨决斗紫", "kettle_no": KETTLE_C},
    )
    assert r.status_code == 200, r.text
    return r.json()["id"]


def _count(db, sql: str, params: tuple = ()) -> int:
    return int(db.conn.execute(sql, tuple(params)).fetchone()[0])


def _concurrent_posts(base_url: str, headers: dict[str, str], path: str, payloads: list[dict]):
    """两路请求用同一道启动门尽可能同时发出；每路线程独立 httpx.Client。"""
    start_gate = threading.Event()
    results: list[tuple[int, dict]] = []
    results_lock = threading.Lock()

    def worker(payload: dict) -> None:
        start_gate.wait(timeout=10)
        with httpx.Client(base_url=base_url, timeout=20) as http:
            r = http.post(path, headers=headers, json=payload)
            try:
                body = r.json()
            except Exception:
                body = {"raw": r.text}
            with results_lock:
                results.append((r.status_code, body))

    with ThreadPoolExecutor(max_workers=len(payloads)) as pool:
        futures = [pool.submit(worker, p) for p in payloads]
        time.sleep(0.2)  # 等所有 worker 都停在启动门前
        start_gate.set()
        for f in futures:
            f.result(timeout=30)
    return results


def _feed(lot_id: int, channel: str, wet: float) -> dict:
    return {
        "lot_id": lot_id,
        "channel": channel,
        "wet_weight_g": wet,
        "solvent_reduction_g": 3.0,
        "same_pen_aligned": True,
    }


# ---------------------------------------------------------------------------
# R1. 种子状态：釜丙对中灯灭 —— 两路同时正式投料，均被拒，正式行零增
# ---------------------------------------------------------------------------


def test_race_unaligned_duel_two_routes_neither_lands_formal(race_env):
    base = race_env["base_url"]
    db = race_env["db"]
    with httpx.Client(base_url=base, timeout=15) as http:
        headers = _headers(http)
        lot_id = _create_lot(http, headers, "IG-F03-RACE-R1")

        results = _concurrent_posts(
            base,
            headers,
            f"/api/kettles/{KETTLE_C}/feed",
            [_feed(lot_id, "A", 118.0), _feed(lot_id, "B", 119.5)],
        )

        codes = sorted(code for code, _ in results)
        assert codes == [422, 422], results
        assert all("对中" in body.get("detail", "") for _, body in results), results

        assert _count(db, "SELECT COUNT(*) FROM feed_registrations WHERE kettle_no=?", (KETTLE_C,)) == 0
        k = http.get(f"/api/kettles/{KETTLE_C}", headers=headers).json()["kettle"]
        assert k["aligned"] is False
        assert k["channel_a_open"] is True
        assert k["channel_b_open"] is True


# ---------------------------------------------------------------------------
# R2. 归中后两名投料员抢同一通道 A：原子占用，恰好一路正式行
# ---------------------------------------------------------------------------


def test_race_same_channel_duel_exactly_one_formal_row(race_env):
    base = race_env["base_url"]
    db = race_env["db"]
    with httpx.Client(base_url=base, timeout=15) as http:
        headers = _headers(http)
        lot_id = _create_lot(http, headers, "IG-F03-RACE-R2")

        ra = http.post(
            f"/api/kettles/{KETTLE_C}/align",
            headers=headers,
            json={"aligned": True, "pin_seated": True, "eccentricity_mm": 0.2},
        )
        assert ra.status_code == 200, ra.text

        results = _concurrent_posts(
            base,
            headers,
            f"/api/kettles/{KETTLE_C}/feed",
            [_feed(lot_id, "A", 300.0), _feed(lot_id, "A", 301.0)],
        )

        codes = [code for code, _ in results]
        assert codes.count(200) == 1, f"必须恰好一路成功，实际 {results}"
        assert codes.count(422) == 1, f"落败一路必须 422，实际 {results}"

        formal = db.conn.execute(
            "SELECT COUNT(*) FROM feed_registrations WHERE kettle_no=? AND channel='A'",
            (KETTLE_C,),
        ).fetchone()[0]
        assert int(formal) == 1  # 绝不能两路都落成正式行

        k = http.get(f"/api/kettles/{KETTLE_C}", headers=headers).json()["kettle"]
        assert k["channel_a_open"] is False


# ---------------------------------------------------------------------------
# R3. 未对中时两路同时写草稿袋：两笔草稿都保留并标未对中，正式账零增
# ---------------------------------------------------------------------------


def test_race_draft_duel_both_bags_parked_zero_formal(race_env):
    base = race_env["base_url"]
    db = race_env["db"]
    with httpx.Client(base_url=base, timeout=15) as http:
        headers = _headers(http)
        lot_id = _create_lot(http, headers, "IG-F03-RACE-R3")

        results = _concurrent_posts(
            base,
            headers,
            f"/api/kettles/{KETTLE_C}/feed-drafts",
            [
                {**_feed(lot_id, "A", 140.0), "note": "投料员甲草稿"},
                {**_feed(lot_id, "B", 141.0), "note": "投料员乙草稿"},
            ],
        )

        assert all(code in (200, 201) for code, _ in results), results
        drafts = http.get(
            "/api/feed-drafts", headers=headers, params={"kettle_no": KETTLE_C}
        ).json()["drafts"]
        assert len(drafts) == 2
        assert {d["wet_weight_g"] for d in drafts} == {140.0, 141.0}
        assert all(d["alignment_state"] == "未对中" for d in drafts)
        assert all("未对中" in d["wet_label"] for d in drafts)
        assert _count(db, "SELECT COUNT(*) FROM feed_registrations WHERE kettle_no=?", (KETTLE_C,)) == 0


# ---------------------------------------------------------------------------
# R4. 同一笔草稿被两路同时升正：恰好一次升正，正式行仅一行
# ---------------------------------------------------------------------------


def test_race_promote_duel_single_promotion(race_env):
    base = race_env["base_url"]
    db = race_env["db"]
    with httpx.Client(base_url=base, timeout=15) as http:
        headers = _headers(http)
        lot_id = _create_lot(http, headers, "IG-F03-RACE-R4")

        rd = http.post(
            f"/api/kettles/{KETTLE_C}/feed-drafts",
            headers=headers,
            json=_feed(lot_id, "A", 177.0),
        )
        assert rd.status_code in (200, 201), rd.text
        draft_id = rd.json()["draft"]["id"]

        ra = http.post(
            f"/api/kettles/{KETTLE_C}/align",
            headers=headers,
            json={"aligned": True, "pin_seated": True, "eccentricity_mm": 0.1},
        )
        assert ra.status_code == 200, ra.text

        results = _concurrent_posts(
            base,
            headers,
            f"/api/feed-drafts/{draft_id}/promote",
            [{}, {}],
        )
        # promote 是 POST 无体；并发助手会把 {} 作为 JSON body 发送，FastAPI 无 body 模型也接受
        codes = [code for code, _ in results]
        assert codes.count(200) == 1, f"同一草稿只能升正一次，实际 {results}"
        assert all(code in (200, 409, 422) for code in codes), results

        assert _count(db, "SELECT COUNT(*) FROM feed_registrations WHERE draft_id=?", (draft_id,)) == 1
        draft = http.get("/api/feed-drafts", headers=headers, params={"lot_id": lot_id}).json()["drafts"][0]
        assert draft["alignment_state"] == "已升正"
