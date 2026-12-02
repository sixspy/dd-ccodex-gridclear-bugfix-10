"""gridclear-bugfix-10 · 争用失败测：抢「回退清缓存互斥」不得双成。

键：「回退清缓存互斥」（落库键形为 ``回退清缓存互斥:period-<period_id>``）。

盯三种争用形态：
  1. 互斥键被占位（另一个回退在途）→ 新回退必须 409，并写「回退互斥争用」审计；
  2. 两个并发双请求同时打同一时段回退（屏障 + 双线程 + 两个 TestClient）→
     必须恰好一个 200、一个 409；曲线版本/回退单/回退审计各只增一，
     缓存世代只推进一次，事后互斥键释放、不留死锁；
  3. 并发脚本 artifacts/race_gc_b10_cache.py 存在且内含并发双请求与对打序列。

红态鉴别力：在没有互斥的朴素实现上，两个请求会双双 200（双成），
本文件的 ``assert statuses == [200, 409]`` 与计数断言会直接变红。
"""
from __future__ import annotations

import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import curve_cache
from app import app
from db import connect, init_db

ROOT = Path(__file__).resolve().parents[1]
MUTEX_LABEL = "回退清缓存互斥"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr("db.DB_PATH", tmp_path / "gc_b10_race.db")
    init_db()
    curve_cache.reset_hot_cache()
    client = TestClient(app)
    token = client.post(
        "/api/login", json={"username": "dispatcher", "password": "grid123"}
    ).json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    pid = client.get("/api/market/periods", headers=headers).json()["items"][0]["id"]
    yield {"client": client, "headers": headers, "pid": pid}
    curve_cache.reset_hot_cache()


def _prepare_rollback_target(env: dict, tag: str) -> None:
    """准备 v1 基线 + v2 标记曲线，使回退目标 v1 有意义。

    闸开时改报价/发版本，再关闸（并发回退本身不依赖闸态，但场景贴近真实）。
    """
    c, h, pid = env["client"], env["headers"], env["pid"]
    assert c.post(
        "/api/market/bids",
        headers=h,
        json={
            "period_id": pid,
            "unit_code": "U-TH-01",
            "segment_no": 2,
            "price_yuan_mwh": 777.0,
            "quantity_mwh": 70,
        },
    ).status_code == 200
    pub = c.post(
        f"/api/market/curves/{pid}/publish",
        headers=h,
        json={"reason": f"race 准备 v2 / {tag}"},
    )
    assert pub.status_code == 200, pub.text
    assert c.post(f"/api/gates/{pid}/close", headers=h).status_code == 200


def _audit_count(env: dict, action: str, tag: str | None = None) -> int:
    c, h = env["client"], env["headers"]
    logs = c.get(
        "/api/audit/logs", headers=h, params={"action": action, "limit": 300}
    ).json()["items"]
    if tag is None:
        return len(logs)
    count = 0
    for row in logs:
        detail = row.get("detail_json") or "{}"
        if tag in detail or tag in (row.get("reason") or ""):
            count += 1
    return count


# --------------------------------------------------------------------------- #
# 键契约
# --------------------------------------------------------------------------- #


def test_mutex_key_contract_is_named_rollback_cache_mutex():
    """互斥键必须使用规范名「回退清缓存互斥」并按时段隔离。"""
    assert curve_cache.MUTEX_NAME == MUTEX_LABEL
    assert curve_cache.mutex_key(1) == f"{MUTEX_LABEL}:period-1"
    assert curve_cache.mutex_key(42) == f"{MUTEX_LABEL}:period-42"
    # 键必须能落在既有 row_locks 主键体系里（TEXT PRIMARY KEY）
    assert len(curve_cache.mutex_key(1)) < 200


# --------------------------------------------------------------------------- #
# 静态争用：预占互斥键 → 回退必须 409
# --------------------------------------------------------------------------- #


def test_preheld_mutex_blocks_rollback_with_conflict_audit(env):
    c, h, pid = env["client"], env["headers"], env["pid"]
    key = curve_cache.mutex_key(pid)

    # 用既有锁接口模拟「另一个回退正在持有互斥」
    acquired = c.post("/api/locks/acquire", headers=h, json={"lock_key": key, "ttl_seconds": 300})
    assert acquired.status_code == 200, acquired.text
    assert acquired.json()["holder"] == "dispatcher"

    resp = c.post(
        f"/api/market/curves/{pid}/rollback",
        headers=h,
        json={"target_version": 1, "reason": "互斥占位时回退"},
    )
    assert resp.status_code == 409, resp.text
    detail = resp.json()["detail"]
    assert MUTEX_LABEL in detail or "互斥" in detail

    # 争用必须留审计，且目标就是规范互斥键
    contention = c.get(
        "/api/audit/logs", headers=h, params={"action": "回退互斥争用", "limit": 20}
    ).json()["items"]
    assert contention, "缺少「回退互斥争用」审计"
    assert any(row["target"] == key for row in contention)

    # 持锁方释放后，回退恢复成功
    released = c.post("/api/locks/release", headers=h, json={"lock_key": key})
    assert released.status_code == 200, released.text
    ok = c.post(
        f"/api/market/curves/{pid}/rollback",
        headers=h,
        json={"target_version": 1, "reason": "释放后回退"},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["rolled_back"] is True


def test_expired_mutex_lease_can_be_taken_over(env):
    """TTL 过期的僵死互斥不应永久堵死回退（租约接管）。"""
    c, h, pid = env["client"], env["headers"], env["pid"]
    key = curve_cache.mutex_key(pid)
    with connect() as conn:
        conn.execute(
            "INSERT INTO row_locks(lock_key,holder,acquired_at,ttl_seconds) VALUES (?,?,?,?)",
            (key, "crashed-rollback", "2000-01-01T00:00:00", 1),
        )
        conn.commit()
    resp = c.post(
        f"/api/market/curves/{pid}/rollback",
        headers=h,
        json={"target_version": 1, "reason": "过期租约接管"},
    )
    assert resp.status_code == 200, resp.text
    # 结束后键被本请求释放
    with connect() as conn:
        left = conn.execute(
            "SELECT COUNT(*) c FROM row_locks WHERE lock_key=?", (key,)
        ).fetchone()["c"]
    assert left == 0


# --------------------------------------------------------------------------- #
# 真并发：双请求打回退，不得双成
# --------------------------------------------------------------------------- #


def test_mutex_acquire_arbitrates_concurrent_grab_once(env):
    """直接对「回退清缓存互斥」键做并发抢键：恰好一个持有者，另一个 MutexBusy。"""
    from db import connect as db_connect

    pid = env["pid"]
    key = curve_cache.mutex_key(pid)
    barrier = threading.Barrier(2, timeout=15)
    outcomes: list[str] = []
    outcomes_lock = threading.Lock()

    def grab() -> None:
        barrier.wait()
        conn = db_connect()
        try:
            try:
                curve_cache.acquire_mutex(conn, key, "racer")
                conn.commit()
                with outcomes_lock:
                    outcomes.append("won")
            except curve_cache.MutexBusy:
                conn.rollback()
                with outcomes_lock:
                    outcomes.append("busy")
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda _: grab(), range(2)))

    assert sorted(outcomes) == ["busy", "won"], outcomes
    with connect() as conn:
        holder = conn.execute(
            "SELECT holder FROM row_locks WHERE lock_key=?", (key,)
        ).fetchone()
        assert holder is not None and holder["holder"] == "racer"
        curve_cache.release_mutex(conn, key)
        conn.commit()
        gone = conn.execute(
            "SELECT COUNT(*) c FROM row_locks WHERE lock_key=?", (key,)
        ).fetchone()["c"]
    assert gone == 0


def test_concurrent_double_rollback_exactly_one_succeeds(env):
    tag = f"race-double-{threading.get_ident()}"
    _prepare_rollback_target(env, tag)
    c, h, pid = env["client"], env["headers"], env["pid"]
    key = curve_cache.mutex_key(pid)

    barrier = threading.Barrier(2, timeout=15)

    def fire() -> tuple[int, dict]:
        # 每个线程使用独立 TestClient（独立 ASGI 门户），模拟两个并发 HTTP 客户端
        client = TestClient(app)
        barrier.wait()
        resp = client.post(
            f"/api/market/curves/{pid}/rollback",
            headers=h,
            json={"target_version": 1, "reason": tag},
        )
        body = {}
        if resp.content:
            body = resp.json()
        return resp.status_code, body

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(fire), pool.submit(fire)]
        results = [f.result(timeout=90) for f in futures]

    statuses = sorted(code for code, _ in results)
    assert statuses == [200, 409], f"并发回退出现双成/异常：{results}"
    successes = [body for code, body in results if code == 200]
    conflicts = [body for code, body in results if code == 409]
    assert len(successes) == 1
    assert successes[0]["rolled_back"] is True
    assert "互斥" in conflicts[0].get("detail", "") or "重复" in conflicts[0].get("detail", "") or "占用" in conflicts[0].get("detail", "")

    # 数据库不变量：只产生一个回退版本、一张回退单、一次世代推进
    with connect() as conn:
        rb_versions = conn.execute(
            "SELECT COUNT(*) c FROM curve_versions WHERE period_id=? AND kind='rollback'",
            (pid,),
        ).fetchone()["c"]
        orders = conn.execute(
            "SELECT COUNT(*) c FROM curve_rollback_orders WHERE period_id=?", (pid,)
        ).fetchone()["c"]
        state = conn.execute(
            "SELECT official_curve_version, cache_generation, cache_status "
            "FROM curve_cache_state WHERE period_id=?",
            (pid,),
        ).fetchone()
        mutex_left = conn.execute(
            "SELECT COUNT(*) c FROM row_locks WHERE lock_key=?", (key,)
        ).fetchone()["c"]
        tag_audits = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='曲线回退' AND detail_json LIKE ?",
            (f"%{tag}%",),
        ).fetchone()["c"]
        contention = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='回退互斥争用' AND target=?",
            (key,),
        ).fetchone()["c"]
        duplicate_blocked = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='回退重复拦截' AND target=?",
            (key,),
        ).fetchone()["c"]

    assert rb_versions == 1, f"并发双成导致 {rb_versions} 个回退版本"
    assert orders == 1
    assert state["official_curve_version"] == 3
    assert state["cache_generation"] == 3
    assert state["cache_status"] == "invalidated"  # 回退后等待重建/跑次对齐
    assert mutex_left == 0  # 胜者已释放互斥，无死锁
    assert tag_audits == 1  # 带同一竞态标记的回退审计只有一条
    # 负方必被互斥抢键或重复状态守卫拦下，并留下可审计痕迹（时序错开时走重复拦截）
    assert contention + duplicate_blocked >= 1

    # 竞态结束后再跑正式出清：读到的是回退目标 v1 的点，不是 777
    run = c.post(
        "/api/clearings/run", headers=h, json={"period_id": pid, "run_mode": "formal"}
    )
    assert run.status_code == 200, run.text
    runs = c.get("/api/clearings/runs", headers=h).json()["items"]
    latest = next(r for r in runs if r["period_id"] == pid)
    payload = json.loads(latest["payload_json"])
    assert not any(
        s.get("unit_code") == "U-TH-01"
        and int(s.get("segment_no", 0)) == 2
        and abs(float(s.get("offer_price", 0)) - 777.0) < 1e-6
        for s in payload["slices"]
    )
    assert payload["cache"]["aligned"] is True


def test_concurrent_same_idempotency_key_single_effect(env):
    """同一幂等键的并发重试：唯一回退单兜底，即便时序错开也只生效一次。"""
    tag = f"race-idem-{threading.get_ident()}"
    _prepare_rollback_target(env, tag)
    c, h, pid = env["client"], env["headers"], env["pid"]
    idem = f"idem-{tag}"
    barrier = threading.Barrier(2, timeout=15)

    def fire():
        client = TestClient(app)
        barrier.wait()
        resp = client.post(
            f"/api/market/curves/{pid}/rollback",
            headers=h,
            json={"target_version": 1, "reason": tag, "idempotency_key": idem},
        )
        return resp.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        codes = sorted(f.result(timeout=90) for f in (pool.submit(fire), pool.submit(fire)))
    assert codes == [200, 409], codes

    with connect() as conn:
        orders = conn.execute(
            "SELECT COUNT(*) c FROM curve_rollback_orders WHERE idempotency_key=?",
            (idem,),
        ).fetchone()["c"]
        rb_versions = conn.execute(
            "SELECT COUNT(*) c FROM curve_versions WHERE period_id=? AND kind='rollback'",
            (pid,),
        ).fetchone()["c"]
    assert orders == 1
    assert rb_versions == 1


# --------------------------------------------------------------------------- #
# 脚本 artifacts 与交付约束
# --------------------------------------------------------------------------- #


def test_race_script_artifact_present_with_concurrent_duel():
    """race_gc_b10_cache 脚本就位，内含并发双请求与回退对打序列，可直接运行。"""
    script = ROOT / "scripts" / "race_gc_b10_cache.py"
    assert script.exists(), "缺少 scripts/race_gc_b10_cache.py"
    text = script.read_text(encoding="utf-8")
    for marker in (
        "Thread",
        "Barrier",
        "rollback",
        "race",
        "duel",
        "回退清缓存互斥",
        "sys.exit",
    ):
        assert marker in text, f"race 脚本缺少 {marker}"
    assert len(text.splitlines()) > 110


def test_race_files_have_no_skips_and_three_files_present():
    tests_dir = ROOT / "tests"
    names = (
        "gc_b10_bid_cache.py",
        "gc_b10_mirage_cache.py",
        "gc_b10_race_cache.py",
    )
    skip_patterns = (
        r"@pytest\.mark\.skip",
        r"@pytest\.mark\.skipif",
        r"(?m)^\s*pytest\.skip\s*\(",
    )
    total = 0
    for name in names:
        text = (tests_dir / name).read_text(encoding="utf-8")
        for pattern in skip_patterns:
            assert not re.search(pattern, text), f"{name} 含跳过标记 {pattern}"
        total += len(text.splitlines())
    assert total > 330  # 三个文件合计超过 330 行（单文件均 >110）
    race_text = (tests_dir / "gc_b10_race_cache.py").read_text(encoding="utf-8")
    assert len(re.findall(r"^def test_", race_text, flags=re.MULTILINE)) >= 5
