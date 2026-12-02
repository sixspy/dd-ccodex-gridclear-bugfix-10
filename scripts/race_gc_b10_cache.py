#!/usr/bin/env python3
"""gridclear-bugfix-10 · race_gc_b10_cache

曲线回退 × 出清缓存「对打」与并发争用脚本（任务锚点脚本）。

两段序列：
  duel（曲线回退脚本对打）：
    v1 夹具基线 → 注入 777 标记点并发布 v2 → 正式跑次暖缓存读到标记点
    → 回退到 v1（回退与缓存失效同一数据库提交，键「回退清缓存互斥」）
    → 再跑正式出清，断言跑次 payload 中 777 旧点清零、310 基线点恢复、
      曲线版本号与缓存世代重新对齐。
  race（并发双请求打回退）：
    屏障同步后两个线程同时 POST 同一时段回退，断言恰好一个 200、一个 409，
    回退版本/回退单/回退审计各只增一，缓存世代只推进一次，互斥键事后释放。

运行方式：
  python scripts/race_gc_b10_cache.py                 # 进程内 TestClient + 临时库
  python scripts/race_gc_b10_cache.py --phase duel     # 只跑顺序对打
  python scripts/race_gc_b10_cache.py --phase race     # 只跑并发争用
  python scripts/race_gc_b10_cache.py --http http://127.0.0.1:12535
                                                       # 打已起栈的真实 HTTP 服务
退出码：全部断言通过 0，否则 1（可直接进 CI / 验收）。
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

MUTEX_LABEL = "回退清缓存互斥"
MARKER_UNIT = "U-TH-01"
MARKER_SEG = 2
MARKER_PRICE = 777.0
BASELINE_PRICE = 310.0

FAILURES: list[str] = []


def check(cond: bool, msg: str) -> None:
    if cond:
        print(f"  [PASS] {msg}")
    else:
        print(f"  [FAIL] {msg}")
        FAILURES.append(msg)


def banner(title: str) -> None:
    print("\n" + "=" * 72)
    print(f"  {title}")
    print("=" * 72)


# --------------------------------------------------------------------------- #
# 传输层：进程内 TestClient / 真实 HTTP
# --------------------------------------------------------------------------- #


class InprocWorld:
    mode = "inproc"

    def __init__(self) -> None:
        self.tmp_dir = tempfile.mkdtemp(prefix="gc_b10_race_")
        import db

        db.DB_PATH = Path(self.tmp_dir) / "race_gc_b10_cache.db"
        db.init_db()
        import curve_cache

        curve_cache.reset_hot_cache()
        from fastapi.testclient import TestClient

        from app import app

        self.app = app
        self._client = TestClient(app)
        self.token = self.login("dispatcher", "grid123")

    def login(self, user: str, password: str) -> str:
        resp = self._client.post(
            "/api/login", json={"username": user, "password": password}
        )
        return resp.json()["token"]

    def auth_headers(self, token: str | None = None) -> dict[str, str]:
        return {"Authorization": "Bearer " + (token or self.token)}

    def request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        client: Any | None = None,
        token: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        c = client or self._client
        headers = self.auth_headers(token)
        if method == "GET":
            resp = c.get(path, headers=headers)
        else:
            resp = c.post(path, headers=headers, json=body)
        try:
            data = resp.json() if resp.content else {}
        except Exception:
            data = {"raw": resp.text}
        return resp.status_code, data

    def new_client(self) -> Any:
        from fastapi.testclient import TestClient

        return TestClient(self.app)

    def db(self):
        import db

        return db.connect()


class HttpWorld:
    mode = "http"

    def __init__(self, base_url: str) -> None:
        self.base = base_url.rstrip("/")
        self.token = self.login("dispatcher", "grid123")

    def _url(self, path: str) -> str:
        return self.base + path

    def login(self, user: str, password: str) -> str:
        payload = json.dumps({"username": user, "password": password}).encode()
        req = urllib.request.Request(
            self._url("/api/login"), data=payload, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode())["token"]

    def request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        client: Any | None = None,  # noqa: ARG002（HTTP 模式每调用独立请求）
        token: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Authorization": "Bearer " + (token or self.token)}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self._url(path), data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw = resp.read().decode()
                return resp.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode()
            try:
                return exc.code, json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                return exc.code, {"raw": raw}

    def new_client(self) -> Any:
        return self

    def db(self):
        return None


# --------------------------------------------------------------------------- #
# 场景辅助
# --------------------------------------------------------------------------- #


def latest_run_payload(world: Any, pid: int) -> tuple[dict, dict]:
    code, data = world.request("GET", "/api/clearings/runs")
    assert code == 200, data
    for row in data["items"]:
        if row["period_id"] == pid:
            payload = row["payload_json"]
            if isinstance(payload, str):
                payload = json.loads(payload)
            return row, payload
    raise AssertionError(f"period {pid} 无跑次")


def has_price(payload: dict, unit: str, seg: int, price: float) -> bool:
    return any(
        s.get("unit_code") == unit
        and int(s.get("segment_no", -1)) == seg
        and abs(float(s.get("offer_price", -1)) - price) < 1e-6
        for s in payload.get("slices", [])
    )


def status_of(world: Any, pid: int) -> dict:
    code, data = world.request("GET", f"/api/market/curves/{pid}")
    assert code == 200, data
    return data


def prepare_marker_v2(world: Any, pid: int, tag: str) -> None:
    """闸开时注入 777 标记点并发布 v2，随后关闸。"""
    code, data = world.request(
        "POST",
        "/api/market/bids",
        {
            "period_id": pid,
            "unit_code": MARKER_UNIT,
            "segment_no": MARKER_SEG,
            "price_yuan_mwh": MARKER_PRICE,
            "quantity_mwh": 70,
        },
    )
    check(code == 200, f"[{tag}] 标记报价段提交成功 ({code} {data.get('detail', '')})")
    code, data = world.request(
        "POST", f"/api/market/curves/{pid}/publish", {"reason": f"race-script {tag} v2"}
    )
    check(code == 200 and data.get("version_no") == 2, f"[{tag}] 曲线发布为 v2 ({code})")
    code, _ = world.request("POST", f"/api/gates/{pid}/close")
    check(code == 200, f"[{tag}] 申报闸关闭 ({code})")


# --------------------------------------------------------------------------- #
# 序列一：顺序对打（回退 vs 缓存）
# --------------------------------------------------------------------------- #


def run_duel(world: Any) -> int:
    banner("序列一 · 曲线回退脚本对打：回退后出清不得读旧点")
    code, periods_data = world.request("GET", "/api/market/periods")
    assert code == 200, periods_data
    pid = periods_data["items"][0]["id"]
    print(f"  使用时段 period_id={pid}（{periods_data['items'][0]['period_code']}）")

    st0 = status_of(world, pid)
    check(st0["active_version"]["version_no"] == 1, "夹具基线曲线为 v1")

    code, data = world.request(
        "POST", "/api/clearings/run", {"period_id": pid, "run_mode": "trial"}
    )
    check(code == 200, f"v1 试算暖缓存成功 ({code})")
    _, payload = latest_run_payload(world, pid)
    check(payload["cache"]["aligned"] is True and payload["cache"]["curve_version"] == 1,
          "v1 跑次记录曲线版本/缓存世代对齐 gen1")

    tag = f"duel-{int(time.time())}"
    prepare_marker_v2(world, pid, tag)

    code, data = world.request(
        "POST", "/api/clearings/run", {"period_id": pid, "run_mode": "formal"}
    )
    check(code == 200, f"v2 正式出清成功 ({code} {data.get('detail', '')})")
    row2, payload2 = latest_run_payload(world, pid)
    check(has_price(payload2, MARKER_UNIT, MARKER_SEG, MARKER_PRICE),
          "v2 跑次读到 777 标记点（缓存链确实在服务新曲线）")
    check(payload2["cache"]["curve_version"] == 2 and payload2["cache"]["aligned"] is True,
          "v2 跑次缓存对齐 v2/gen2")
    check(abs(float(row2["marginal_price"]) - 778.0) < 1e-6,
          f"v2 边际电价按标记点抬升至 778（实际 {row2['marginal_price']}）")

    code, rb = world.request(
        "POST",
        f"/api/market/curves/{pid}/rollback",
        {"target_version": 1, "reason": f"对打回退 {tag}"},
    )
    check(code == 200, f"回退请求成功 ({code} {rb.get('detail', '') if isinstance(rb, dict) else ''})")
    check(rb.get("new_version") == 3, f"回退生成新正式版本 v3（实际 {rb.get('new_version')}）")
    check(rb.get("cache", {}).get("cache_generation") == 3,
          "回退同事务把缓存世代推进到 gen3")
    check(rb.get("cache", {}).get("cleared") is True, "回退响应声明缓存已真实失效")
    check(rb.get("mutex_key") == f"{MUTEX_LABEL}:period-{pid}",
          f"互斥键为「{MUTEX_LABEL}:period-{pid}」")

    st = status_of(world, pid)
    check(st["cache"]["aligned"] is False and st["cache"]["cache_status"] == "invalidated",
          "回退后状态接口如实报告缓存未对齐/已失效（无假通）")

    code, run3 = world.request(
        "POST", "/api/clearings/run", {"period_id": pid, "run_mode": "formal"}
    )
    check(code == 200, f"回退后正式出清成功 ({code} {run3.get('detail', '') if isinstance(run3, dict) else ''})")
    _, payload3 = latest_run_payload(world, pid)
    check(not has_price(payload3, MARKER_UNIT, MARKER_SEG, MARKER_PRICE),
          "回退后跑次中 777 旧点清零（不存在隐蔽双影）")
    check(has_price(payload3, MARKER_UNIT, MARKER_SEG, BASELINE_PRICE),
          "回退目标 v1 的 310 基线点恢复进入跑次")
    check(payload3["cache"]["aligned"] is True
          and payload3["cache"]["curve_version"] == 3
          and payload3["cache"]["cache_generation"] == 3,
          "回退后跑次曲线版本号与缓存世代重新对齐 v3/gen3")

    verify_code, verify = world.request("POST", f"/api/market/curves/{pid}/cache/verify")
    check(verify_code == 200 and verify.get("ok") is True, "缓存核对接口判定全部对齐")
    print("  序列一完成。")
    return 0 if not FAILURES else 1


# --------------------------------------------------------------------------- #
# 序列二：并发双请求抢互斥
# --------------------------------------------------------------------------- #


def run_race(world: Any) -> int:
    banner("序列二 · 并发双请求打回退：抢「回退清缓存互斥」不得双成")
    code, periods_data = world.request("GET", "/api/market/periods")
    assert code == 200
    items = periods_data["items"]
    pid = items[1]["id"] if len(items) > 1 else items[0]["id"]
    key = f"{MUTEX_LABEL}:period-{pid}"
    tag = f"race-{int(time.time()*1000)}"
    print(f"  使用时段 period_id={pid}，互斥键={key}，竞态标记={tag}")

    prepare_marker_v2(world, pid, tag)

    barrier = threading.Barrier(2, timeout=20)
    results: list[tuple[int, dict[str, Any]]] = []
    results_lock = threading.Lock()

    def fire() -> None:
        client = world.new_client()
        barrier.wait()
        code, data = world.request(
            "POST",
            f"/api/market/curves/{pid}/rollback",
            {"target_version": 1, "reason": f"并发回退 {tag}"},
            client=client,
        )
        with results_lock:
            results.append((code, data))

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: fire(), range(2)))

    results.sort(key=lambda x: x[0])
    codes = [c for c, _ in results]
    print(f"  并发响应状态码：{codes}")
    check(codes == [200, 409], f"恰好一成一败（实际 {codes}），无双成")
    success = [d for c, d in results if c == 200]
    conflict = [d for c, d in results if c == 409]
    check(len(success) == 1 and success[0].get("rolled_back") is True,
          "唯一成功响应携带 rolled_back=true")
    detail = str(conflict[0].get("detail", "")) if conflict else ""
    check(("互斥" in detail or "重复" in detail or "占用" in detail),
          f"负方 409 原因为互斥/重复拦截：{detail}")

    st = status_of(world, pid)
    check(st["active_version"]["version_no"] == 3, "并发后正式曲线只到 v3（仅一次回退）")
    check(st["cache"]["cache_generation"] == 3, "缓存世代只推进一次到 gen3")

    # 负方/争用审计可查（path 自带 query，两种传输层都直接透传）
    code, audit = world.request("GET", "/api/audit/logs?limit=300")
    audit_items = audit.get("items", []) if code == 200 else []
    tag_rollbacks = [a for a in audit_items if a.get("action") == "曲线回退" and tag in (a.get("detail_json") or "")]
    contentions = [
        a
        for a in audit_items
        if a.get("action") in ("回退互斥争用", "回退重复拦截") and a.get("target") == key
    ]
    check(len(tag_rollbacks) == 1, f"带竞态标记的曲线回退审计恰好 1 条（实际 {len(tag_rollbacks)}）")
    check(len(contentions) >= 1, f"负方争用/重复拦截审计至少 1 条（实际 {len(contentions)}）")

    # 互斥键事后释放（API 可见 row_locks）
    code, locks = world.request("GET", "/api/locks")
    if code == 200:
        left = [l for l in locks.get("items", []) if l.get("lock_key") == key]
        check(not left, "回退结束后互斥键已释放，无死锁占位")
    else:
        print(f"  [WARN] /api/locks 不可用（{code}），跳过键释放 API 核对")

    # 竞态后跑次读到的仍是回退目标点
    code, run = world.request(
        "POST", "/api/clearings/run", {"period_id": pid, "run_mode": "formal"}
    )
    check(code == 200, f"竞态后正式出清成功 ({code})")
    if code == 200:
        _, payload = latest_run_payload(world, pid)
        check(not has_price(payload, MARKER_UNIT, MARKER_SEG, MARKER_PRICE),
              "竞态后跑次不含 777 旧点")
        check(payload["cache"]["aligned"] is True, "竞态后缓存重新对齐")

    # 进程内模式可直接核对数据库不变量
    conn = world.db()
    if conn is not None:
        try:
            rb_versions = conn.execute(
                "SELECT COUNT(*) c FROM curve_versions WHERE period_id=? AND kind='rollback'",
                (pid,),
            ).fetchone()["c"]
            orders = conn.execute(
                "SELECT COUNT(*) c FROM curve_rollback_orders WHERE period_id=?", (pid,)
            ).fetchone()["c"]
            mutex_left = conn.execute(
                "SELECT COUNT(*) c FROM row_locks WHERE lock_key=?", (key,)
            ).fetchone()["c"]
            check(rb_versions == 1, f"DB 中 rollback 版本恰好 1 个（实际 {rb_versions}）")
            check(orders == 1, f"DB 中回退单恰好 1 张（实际 {orders}）")
            check(mutex_left == 0, f"DB 中互斥键残留 0 行（实际 {mutex_left}）")
        finally:
            conn.close()

    print("  序列二完成。")
    return 0 if not FAILURES else 1


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="gridclear-bugfix-10 回退清缓存对打/争用脚本")
    parser.add_argument("--http", dest="http_base", default=None,
                        help="真实服务地址，例如 http://127.0.0.1:12535；缺省走进程内 TestClient")
    parser.add_argument("--phase", choices=["all", "duel", "race"], default="all")
    args = parser.parse_args(argv)

    print(f"gridclear-bugfix-10 · race_gc_b10_cache · 互斥键「{MUTEX_LABEL}」")
    if args.http_base:
        print(f"传输模式：HTTP {args.http_base}")
        world: Any = HttpWorld(args.http_base)
    else:
        print("传输模式：进程内 TestClient（临时数据库）")
        world = InprocWorld()

    rc = 0
    if args.phase in ("all", "duel"):
        rc |= run_duel(world)
    # duel 会在 pid[0] 留下 v3；race 固定使用 pid[1]，互不干扰
    if args.phase in ("all", "race"):
        rc |= run_race(world)

    banner("结果")
    if FAILURES:
        print(f"  失败断言 {len(FAILURES)} 条：")
        for msg in FAILURES:
            print(f"   - {msg}")
        print("  race_gc_b10_cache: FAIL")
        return 1
    print("  全部对打与争用断言通过：race_gc_b10_cache: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
