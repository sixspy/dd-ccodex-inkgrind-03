#!/usr/bin/env python3
"""inkgrind-03 · 并发双请求脚本：race_ig_f03_wet_duel.py

让两名投料员（两个线程、同一启动门）同时向试磨釜丙（kettle_no=3，
种子对中灯灭、偏心 1.6mm、上一色紫罗兰）送湿重，验证：

  D1 对中灯灭时 A/B 两路正式投料 → 两路都被对中闸拒绝（422），正式账零增；
  D2 未对中时两路同时写影子草稿袋 → 两笔草稿都在袋且均标「未对中」，正式账零增；
  D3 归中（销钉到位、偏心合格）后两路抢同一通道 A → 原子占用，恰好一路落正式行；
  D4 同一笔草稿被两路同时升正 → 恰好一次升正，正式行只有一行。

用法：
  python race_ig_f03_wet_duel.py                 # 自带临时库 + 内嵌 uvicorn（默认端口 13511）
  python race_ig_f03_wet_duel.py --port 13599   # 指定内嵌端口
  python race_ig_f03_wet_duel.py --base-url http://127.0.0.1:13511  # 打已运行的服务

退出码 0 = 全部争用口径成立；1 = 出现湿重泄漏/双落账等违例。
"""

from __future__ import annotations

import argparse
import os
import socket
import sqlite3
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

KETTLE_C = 3
NIGHT = ("mixer01", "mixer01")

# 让脚本无论从哪个 cwd 启动都能 import 到 backend 包。
sys.path.insert(0, str(Path(__file__).resolve().parent))


def log(line: str) -> None:
    print(f"[duel] {line}", flush=True)


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class EmbeddedServer:
    """在后台线程启动真实 uvicorn，返回 base_url 与数据库路径。"""

    def __init__(self, port: int, db_path: str):
        self.port = port
        self.db_path = db_path
        self._thread: threading.Thread | None = None
        self._server = None

    def __enter__(self) -> str:
        os.environ["INKGRIND_DB"] = self.db_path
        import uvicorn
        from backend.main import app

        config = uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error")
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, name="race-duel-uvicorn", daemon=True)
        self._thread.start()
        base = f"http://127.0.0.1:{self.port}"
        deadline = time.time() + 25
        with httpx.Client(base_url=base, timeout=10) as probe:
            while time.time() < deadline:
                try:
                    if probe.get("/api/health").status_code == 200:
                        return base
                except httpx.HTTPError:
                    pass
                time.sleep(0.1)
        raise RuntimeError("内嵌 uvicorn 未在限时内就绪")

    def __exit__(self, *exc) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=10)


def concurrent_posts(base: str, headers: dict, path: str, payloads: list[dict]):
    """两路请求在同一道启动门后并发发出；每路线程独立 HTTP 客户端。"""
    gate = threading.Event()
    results: list[tuple[int, dict]] = []
    lock = threading.Lock()

    def worker(payload: dict) -> None:
        gate.wait(timeout=15)
        with httpx.Client(base_url=base, timeout=20) as http:
            r = http.post(path, headers=headers, json=payload)
            try:
                body = r.json()
            except Exception:
                body = {"raw": r.text}
            with lock:
                results.append((r.status_code, body))

    with ThreadPoolExecutor(max_workers=len(payloads)) as pool:
        futs = [pool.submit(worker, p) for p in payloads]
        time.sleep(0.3)
        gate.set()
        for fut in futs:
            fut.result(timeout=40)
    return results


def login(http: httpx.Client) -> dict:
    r = http.post("/api/auth/login", json={"username": NIGHT[0], "password": NIGHT[1]})
    r.raise_for_status()
    return {"Authorization": f"Bearer {r.json()['token']}"}


def create_lot(http: httpx.Client, headers: dict, code: str) -> int:
    r = http.post(
        "/api/lots",
        headers=headers,
        json={"lot_code": code, "hue_name": "夜磨决斗紫罗兰", "kettle_no": KETTLE_C},
    )
    r.raise_for_status()
    return r.json()["id"]


def db_count(db_path: str, sql: str, params: tuple = ()) -> int:
    conn = sqlite3.connect(db_path)
    try:
        return int(conn.execute(sql, params).fetchone()[0])
    finally:
        conn.close()


def feed_payload(lot_id: int, channel: str, wet: float) -> dict:
    return {
        "lot_id": lot_id,
        "channel": channel,
        "wet_weight_g": wet,
        "solvent_reduction_g": 3.0,
        "same_pen_aligned": True,
    }


def run_duel(base: str, db_path: str | None) -> tuple[bool, list[str]]:
    checks: list[str] = []
    ok_all = True

    def check(name: str, condition: bool, detail: str = "") -> None:
        nonlocal ok_all
        ok_all = ok_all and condition
        checks.append(f"[{'PASS' if condition else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
        log(checks[-1])

    with httpx.Client(base_url=base, timeout=15) as http:
        headers = login(http)
        tag = time.strftime("%H%M%S")

        # ---------- D1：灯灭，A/B 两路正式投料同时打向釜丙 ----------
        lot1 = create_lot(http, headers, f"IG-F03-DUEL-D1-{tag}")
        r1 = concurrent_posts(
            base,
            headers,
            f"/api/kettles/{KETTLE_C}/feed",
            [feed_payload(lot1, "A", 118.0), feed_payload(lot1, "B", 119.5)],
        )
        codes1 = sorted(c for c, _ in r1)
        check(
            "D1 未对中双路正式投料均被对中闸拒绝",
            codes1 == [422, 422] and all("对中" in b.get("detail", "") for _, b in r1),
            f"codes={codes1}",
        )
        if db_path:
            n = db_count(db_path, "SELECT COUNT(*) FROM feed_registrations WHERE kettle_no=?", (KETTLE_C,))
            check("D1 釜丙正式湿重行零增", n == 0, f"formal_rows={n}")
        k3 = http.get(f"/api/kettles/{KETTLE_C}", headers=headers).json()["kettle"]
        check("D1 对中灯仍灭且两路通道仍开放", not k3["aligned"] and k3["channel_a_open"] and k3["channel_b_open"])

        # ---------- D2：灯灭，两路同时写影子草稿袋 ----------
        lot2 = create_lot(http, headers, f"IG-F03-DUEL-D2-{tag}")
        r2 = concurrent_posts(
            base,
            headers,
            f"/api/kettles/{KETTLE_C}/feed-drafts",
            [{**feed_payload(lot2, "A", 140.0), "note": "投料员甲草稿"},
             {**feed_payload(lot2, "B", 141.0), "note": "投料员乙草稿"}],
        )
        check("D2 两笔草稿均创建成功", all(c in (200, 201) for c, _ in r2), f"codes={[c for c,_ in r2]}")
        drafts = http.get("/api/feed-drafts", headers=headers, params={"kettle_no": KETTLE_C}).json()["drafts"]
        d2 = [d for d in drafts if d["lot_id"] == lot2]
        check(
            "D2 两笔草稿都带未对中字样且克数完整",
            len(d2) == 2 and {d["wet_weight_g"] for d in d2} == {140.0, 141.0}
            and all(d["alignment_state"] == "未对中" and "未对中" in d["wet_label"] for d in d2),
            f"drafts={len(d2)}",
        )
        if db_path:
            n = db_count(db_path, "SELECT COUNT(*) FROM feed_registrations WHERE kettle_no=?", (KETTLE_C,))
            check("D2 草稿未泄漏进正式账", n == 0, f"formal_rows={n}")

        # ---------- D3：归中后两名投料员抢同一通道 A ----------
        lot3 = create_lot(http, headers, f"IG-F03-DUEL-D3-{tag}")
        ra = http.post(
            f"/api/kettles/{KETTLE_C}/align",
            headers=headers,
            json={"aligned": True, "pin_seated": True, "eccentricity_mm": 0.2, "note": "决斗前刮刀归中"},
        )
        check("D3 对中回执写入成功", ra.status_code == 200, f"status={ra.status_code}")
        r3 = concurrent_posts(
            base,
            headers,
            f"/api/kettles/{KETTLE_C}/feed",
            [feed_payload(lot3, "A", 300.0), feed_payload(lot3, "A", 301.0)],
        )
        codes3 = [c for c, _ in r3]
        check(
            "D3 同通道双抢恰好一路落正式行、另一路 422",
            codes3.count(200) == 1 and codes3.count(422) == 1,
            f"codes={codes3} bodies={[b.get('status') or b.get('detail') for _, b in r3]}",
        )
        if db_path:
            n = db_count(
                db_path,
                "SELECT COUNT(*) FROM feed_registrations WHERE kettle_no=? AND channel='A'",
                (KETTLE_C,),
            )
            check("D3 A 通道正式行只有一行（无双落账）", n == 1, f"channel_a_rows={n}")

        # ---------- D4：同一笔草稿两路同时升正 ----------
        lot4 = create_lot(http, headers, f"IG-F03-DUEL-D4-{tag}")
        rd = http.post(
            f"/api/kettles/{KETTLE_C}/feed-drafts",
            headers=headers,
            json=feed_payload(lot4, "A", 177.0),
        )
        draft_id = rd.json()["draft"]["id"]
        # D3 已把 A 路占用，升正走 A 路会被通道闸拦下；这里改用 B 路草稿并释放 A 不影响：
        # 为聚焦升正竞用，新建一笔 B 路草稿（B 路仍开放）。
        rd2 = http.post(
            f"/api/kettles/{KETTLE_C}/feed-drafts",
            headers=headers,
            json=feed_payload(lot4, "B", 178.0),
        )
        draft_b_id = rd2.json()["draft"]["id"]
        r4 = concurrent_posts(
            base,
            headers,
            f"/api/feed-drafts/{draft_b_id}/promote",
            [{}, {}],
        )
        codes4 = [c for c, _ in r4]
        check(
            "D4 同一草稿并发升正恰好一次成功",
            codes4.count(200) == 1 and all(c in (200, 409, 422) for c in codes4),
            f"codes={codes4}",
        )
        if db_path:
            n = db_count(
                db_path,
                "SELECT COUNT(*) FROM feed_registrations WHERE draft_id=?",
                (draft_b_id,),
            )
            check("D4 升正产生的正式行只有一行", n == 1, f"promoted_rows={n}")

    return ok_all, checks


def main() -> int:
    parser = argparse.ArgumentParser(description="inkgrind-03 釜丙湿重并发决斗脚本")
    parser.add_argument("--base-url", default=None, help="已运行服务地址；给出后不再内嵌启动")
    parser.add_argument("--port", type=int, default=13511, help="内嵌服务端口（默认 13511）")
    parser.add_argument("--db", default=None, help="内嵌服务使用的 SQLite 路径（默认临时文件）")
    args = parser.parse_args()

    if args.base_url:
        log(f"打向已运行服务：{args.base_url}")
        ok, _ = run_duel(args.base_url, None)
    else:
        if args.db:
            db_path = args.db
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
            cleanup = False
        else:
            fd, db_path = tempfile.mkstemp(suffix=".sqlite3", prefix="ig-f03-duel-")
            os.close(fd)
            cleanup = True
        try:
            with EmbeddedServer(args.port, db_path) as base:
                log(f"内嵌服务就绪：{base}（db={db_path}）")
                ok, _ = run_duel(base, db_path)
        finally:
            if cleanup:
                try:
                    os.remove(db_path)
                except OSError:
                    pass

    log("RACE_VERDICT: " + ("PASS — 对中灯不亮，湿重未进正式账；争用无双色落账" if ok
                            else "FAIL — 存在湿重泄漏或并发双落账"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
