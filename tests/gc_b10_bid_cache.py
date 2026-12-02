"""gridclear-bugfix-10 · 失败测甲：曲线回退后出清跑次仍读旧点。

夹具：「曲线回退后出清仍读旧点」。

复现链路（红 → 绿）：
  1. 夹具基线曲线 v1（种子报价段，价格均 ≤ 330）落为曲线版本 1，出清缓存冷启动；
  2. 关闸后正式跑次，缓存按 v1 对齐（世代 1 / 版本 1）；
  3. 申报员把 U-TH-01 第 2 段改成标记价 777 并发布曲线 v2，缓存世代推进到 2；
  4. 再跑正式出清，跑次 payload 必须读到 v2 标记点 777（证明缓存链确实在服务曲线）；
  5. 把曲线回退到 v1（甲写法：回退与缓存失效同一数据库提交），新版本 v3；
  6. 回退后再跑正式出清：跑次 payload 不得再含 777 旧点，必须恢复 v1 的 310 点，
     且跑次记录的 curve_version / cache_generation 与正式曲线对齐。

本文件只盯「跑次读旧点」这一模块；缓存状态真假由 gc_b10_mirage_cache 盯，
并发互斥由 gc_b10_race_cache 盯，三者分模块，不靠单点标志救齐三红。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import curve_cache
from app import app
from clearing_engine import merit_order_clear
from db import connect, init_db

ROOT = Path(__file__).resolve().parents[1]

FIXTURE_NAME = "曲线回退后出清仍读旧点"
MARKER_UNIT = "U-TH-01"
MARKER_SEG = 2
MARKER_PRICE = 777.0
BASELINE_SEG2_PRICE = 310.0
DEMAND_MWH = 420.5


# --------------------------------------------------------------------------- #
# 夹具与辅助
# --------------------------------------------------------------------------- #


@pytest.fixture()
def env(tmp_path, monkeypatch):
    db_path = tmp_path / "gc_b10_bid_cache.db"
    monkeypatch.setattr("db.DB_PATH", db_path)
    init_db()
    curve_cache.reset_hot_cache()

    client = TestClient(app)
    token = client.post(
        "/api/login", json={"username": "dispatcher", "password": "grid123"}
    ).json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    periods = client.get("/api/market/periods", headers=headers).json()["items"]
    pid = periods[0]["id"]

    yield {
        "client": client,
        "headers": headers,
        "pid": pid,
        "db_path": db_path,
        "tmp_path": tmp_path,
    }
    curve_cache.reset_hot_cache()


def _status(env: dict, pid: int | None = None) -> dict:
    pid = env["pid"] if pid is None else pid
    resp = env["client"].get(f"/api/market/curves/{pid}", headers=env["headers"])
    assert resp.status_code == 200, resp.text
    return resp.json()


def _latest_run(env: dict, pid: int | None = None) -> tuple[dict, dict]:
    pid = env["pid"] if pid is None else pid
    runs = env["client"].get("/api/clearings/runs", headers=env["headers"]).json()["items"]
    for row in runs:
        if row["period_id"] == pid:
            return row, json.loads(row["payload_json"])
    raise AssertionError(f"period {pid} 没有任何出清跑次")


def _payload_has_price(payload: dict, unit: str, seg: int, price: float) -> bool:
    for sl in payload.get("slices", []):
        if (
            sl.get("unit_code") == unit
            and int(sl.get("segment_no", -1)) == seg
            and abs(float(sl.get("offer_price", -1)) - price) < 1e-6
        ):
            return True
    return False


def _setup_marker_v2(env: dict) -> None:
    """v1 试算暖缓存 → 闸开时注入 777 标记点并发布 v2 → 关闸 → v2 正式跑读标记。"""
    client, headers, pid = env["client"], env["headers"], env["pid"]

    st = _status(env)
    assert st["active_version"]["version_no"] == 1
    assert st["active_version"]["kind"] == "baseline"

    # 闸未关：先以试算跑次把 v1 曲线暖进缓存链（试算不落正式快照链）
    trial = client.post(
        "/api/clearings/run",
        headers=headers,
        json={"period_id": pid, "run_mode": "trial"},
    )
    assert trial.status_code == 200, trial.text
    _, payload_trial = _latest_run(env)
    assert payload_trial["cache"]["aligned"] is True
    assert payload_trial["cache"]["curve_version"] == 1

    # 申报闸开放时才能改报价：注入标记点（v2 新曲线的识别点）
    bid = client.post(
        "/api/market/bids",
        headers=headers,
        json={
            "period_id": pid,
            "unit_code": MARKER_UNIT,
            "segment_no": MARKER_SEG,
            "price_yuan_mwh": MARKER_PRICE,
            "quantity_mwh": 70,
        },
    )
    assert bid.status_code == 200, bid.text

    pub = client.post(
        f"/api/market/curves/{pid}/publish",
        headers=headers,
        json={"reason": f"{FIXTURE_NAME}：注入标记点形成 v2"},
    )
    assert pub.status_code == 200, pub.text
    pub_body = pub.json()
    assert pub_body["version_no"] == 2
    assert pub_body["cache"]["cache_generation"] == 2
    assert pub_body["cache"]["cache_status"] == "invalidated"

    # 发布后关闸，正式出清必须读到 v2 标记点
    close = client.post(f"/api/gates/{pid}/close", headers=headers)
    assert close.status_code == 200, close.text

    run2 = client.post(
        "/api/clearings/run",
        headers=headers,
        json={"period_id": pid, "run_mode": "formal"},
    )
    assert run2.status_code == 200, run2.text
    row2, payload2 = _latest_run(env)
    assert _payload_has_price(payload2, MARKER_UNIT, MARKER_SEG, MARKER_PRICE)
    assert payload2["cache"]["curve_version"] == 2
    assert payload2["cache"]["aligned"] is True
    assert row2["marginal_price"] == pytest.approx(778.0, abs=1e-6)


# --------------------------------------------------------------------------- #
# 失败测甲：核心夹具
# --------------------------------------------------------------------------- #


def test_fixture_rollback_then_formal_run_reads_restored_points(env):
    """夹具「曲线回退后出清仍读旧点」：回退后正式跑次不得仍含 v2 旧标记点。"""
    _setup_marker_v2(env)
    client, headers, pid = env["client"], env["headers"], env["pid"]

    rollback = client.post(
        f"/api/market/curves/{pid}/rollback",
        headers=headers,
        json={"target_version": 1, "reason": FIXTURE_NAME},
    )
    assert rollback.status_code == 200, rollback.text
    rb = rollback.json()
    # 甲写法：回退生成新正式版本 v3，缓存世代同事务推进到 3 并失效
    assert rb["rolled_back"] is True
    assert rb["target_version"] == 1
    assert rb["new_version"] == 3
    assert rb["cache"]["cache_generation"] == 3
    assert rb["cache"]["cache_status"] == "invalidated"
    assert rb["cache"]["cleared"] is True

    st = _status(env)
    assert st["active_version"]["version_no"] == 3
    assert st["active_version"]["kind"] == "rollback"
    assert st["active_version"]["based_on_version"] == 1
    assert st["cache"]["cache_generation"] == 3
    assert st["cache"]["aligned"] is False  # 失效后待跑次/重建重新对齐

    # 回退后再跑正式出清 —— 这是本测甲盯的关键动作
    run3 = client.post(
        "/api/clearings/run",
        headers=headers,
        json={"period_id": pid, "run_mode": "formal"},
    )
    assert run3.status_code == 200, run3.text
    row3, payload3 = _latest_run(env)

    # 旧标记点 777 必须清零
    assert not _payload_has_price(payload3, MARKER_UNIT, MARKER_SEG, MARKER_PRICE), (
        "回退后正式跑次仍读到回退前的旧曲线点 777（隐蔽双影）"
    )
    # 回退目标 v1 的 310 点必须回到跑次
    assert _payload_has_price(payload3, MARKER_UNIT, MARKER_SEG, BASELINE_SEG2_PRICE)

    # 跑次记录的缓存世代与正式曲线版本重新对齐到 v3 / gen3
    cache_meta = payload3["cache"]
    assert cache_meta["curve_version"] == 3
    assert cache_meta["cache_generation"] == 3
    assert cache_meta["aligned"] is True

    # 边际电价必须等于纯函数按 v1 基线曲线重算的结果，而非 v2 的 778
    with connect() as conn:
        v1 = conn.execute(
            "SELECT points_json FROM curve_versions WHERE period_id=? AND version_no=1",
            (pid,),
        ).fetchone()
        bid_row = conn.execute(
            "SELECT price_yuan_mwh FROM bid_segments WHERE period_id=? "
            "AND unit_code=? AND segment_no=?",
            (pid, MARKER_UNIT, MARKER_SEG),
        ).fetchone()
    assert bid_row["price_yuan_mwh"] == BASELINE_SEG2_PRICE
    v1_points = json.loads(v1["points_json"])
    expected = merit_order_clear(
        v1_points,
        [{"participant_key": "grid_demand", "demand_mwh": DEMAND_MWH, "max_price_yuan_mwh": 1500.0}],
        price_cap=1500.0,
    )
    assert row3["marginal_price"] == pytest.approx(expected.marginal_price, abs=1e-6)
    assert row3["marginal_price"] != pytest.approx(778.0, abs=1e-6)


def test_rollback_without_cache_invalidation_would_stale_the_run(env, monkeypatch):
    """变异守卫：若回退事务里缓存失效被旁路，跑次必须能抓到旧点（测试自身的鉴别力）。

    这里直接把缓存链的读取退化为「永不失效的旧快照」，验证断言链确实盯得住
    「跑次仍读旧点」，避免测试写成永远绿的空壳。
    """
    _setup_marker_v2(env)
    client, headers, pid = env["client"], env["headers"], env["pid"]

    # 正常回退（缓存同事务失效）
    rb = client.post(
        f"/api/market/curves/{pid}/rollback",
        headers=headers,
        json={"target_version": 1, "reason": "鉴别力守卫"},
    )
    assert rb.status_code == 200, rb.text

    # 人为制造「缓存假旧」：把热缓存钉在 v2 标记点上且世代伪装对齐
    stale_points = [
        {"unit_code": "U-WD-03", "segment_no": 1, "price_yuan_mwh": 240.0, "quantity_mwh": 60.0},
        {"unit_code": MARKER_UNIT, "segment_no": MARKER_SEG, "price_yuan_mwh": MARKER_PRICE, "quantity_mwh": 70.0},
    ]
    curve_cache.seed_hot_entry_for_test(pid, stale_points, generation=3, curve_version=3)

    run = client.post(
        "/api/clearings/run",
        headers=headers,
        json={"period_id": pid, "run_mode": "formal"},
    )
    # 指纹/世代闸门必须拒绝这份与正式版本不一致的伪缓存，而不是静默读旧点
    assert run.status_code == 409, run.text
    assert "对齐" in run.json()["detail"] or "缓存" in run.json()["detail"]


# --------------------------------------------------------------------------- #
# 甲写法：同事务原子性
# --------------------------------------------------------------------------- #


def test_cache_invalidation_failure_aborts_whole_rollback_no_dirty_curve(env, monkeypatch):
    """甲写法核心：缓存失效失败 → 整段事务失败，正式曲线无脏回退。"""
    _setup_marker_v2(env)
    client, headers, pid = env["client"], env["headers"], env["pid"]
    original = curve_cache.invalidate_curve_cache_state

    def _boom(*args, **kwargs):
        raise curve_cache.CacheInvalidationFailed("注入：出清缓存世代落库失败")

    monkeypatch.setattr(curve_cache, "invalidate_curve_cache_state", _boom)
    resp = client.post(
        f"/api/market/curves/{pid}/rollback",
        headers=headers,
        json={"target_version": 1, "reason": "失效失败整段回滚"},
    )
    assert resp.status_code == 500, resp.text
    detail = resp.json()["detail"]
    assert "回退" in detail and ("事务" in detail or "同提交" in detail)

    # 事务回滚后：正式曲线仍是 v2，标记点 777 仍在，没有 rollback 版本/回退单
    with connect() as conn:
        seg2 = conn.execute(
            "SELECT price_yuan_mwh FROM bid_segments WHERE period_id=? "
            "AND unit_code=? AND segment_no=?",
            (pid, MARKER_UNIT, MARKER_SEG),
        ).fetchone()["price_yuan_mwh"]
        version_count = conn.execute(
            "SELECT COUNT(*) c FROM curve_versions WHERE period_id=?", (pid,)
        ).fetchone()["c"]
        rollback_count = conn.execute(
            "SELECT COUNT(*) c FROM curve_rollback_orders WHERE period_id=?", (pid,)
        ).fetchone()["c"]
        active = conn.execute(
            "SELECT version_no, kind FROM curve_versions WHERE period_id=? AND status='active'",
            (pid,),
        ).fetchone()
        mutex_left = conn.execute(
            "SELECT COUNT(*) c FROM row_locks WHERE lock_key=?",
            (curve_cache.mutex_key(pid),),
        ).fetchone()["c"]

    assert seg2 == MARKER_PRICE
    assert version_count == 2
    assert rollback_count == 0
    assert active["version_no"] == 2 and active["kind"] == "amend"
    assert mutex_left == 0  # 失败路径释放互斥，不留死锁

    # 恢复失效函数后，回退仍可成功（互斥未被污染）
    monkeypatch.setattr(curve_cache, "invalidate_curve_cache_state", original)
    retry = client.post(
        f"/api/market/curves/{pid}/rollback",
        headers=headers,
        json={"target_version": 1, "reason": "恢复后重试"},
    )
    assert retry.status_code == 200, retry.text
    assert retry.json()["new_version"] == 3


# --------------------------------------------------------------------------- #
# 世代对齐、跨时段隔离与跑次留痕
# --------------------------------------------------------------------------- #


def test_verify_and_rebuild_align_generation_after_rollback(env):
    """回退后核对先报未对齐，重建后版本号与缓存世代对齐，旧点清零。"""
    _setup_marker_v2(env)
    client, headers, pid = env["client"], env["headers"], env["pid"]
    rb = client.post(
        f"/api/market/curves/{pid}/rollback",
        headers=headers,
        json={"target_version": 1, "reason": "对齐核对"},
    )
    assert rb.status_code == 200

    verify1 = client.post(f"/api/market/curves/{pid}/cache/verify", headers=headers)
    assert verify1.status_code == 200, verify1.text
    v1body = verify1.json()
    assert v1body["ok"] is False
    assert v1body["checks"]["generation_aligned"] is False
    assert v1body["verdict"] in {"cache_invalidated", "stale_or_mirage"}

    rebuild = client.post(f"/api/market/curves/{pid}/cache/rebuild", headers=headers)
    assert rebuild.status_code == 200, rebuild.text
    rb_body = rebuild.json()
    assert rb_body["aligned"] is True
    assert rb_body["served_curve_version"] == 3
    assert rb_body["served_generation"] == 3

    verify2 = client.post(f"/api/market/curves/{pid}/cache/verify", headers=headers)
    assert verify2.json()["ok"] is True

    run = client.post(
        "/api/clearings/run",
        headers=headers,
        json={"period_id": pid, "run_mode": "formal"},
    )
    assert run.status_code == 200
    _, payload = _latest_run(env)
    assert not _payload_has_price(payload, MARKER_UNIT, MARKER_SEG, MARKER_PRICE)


def test_curve_cache_isolated_per_period_other_vertical(env):
    """题材「其它垂类曲线缓存」：缓存按时段（曲线）隔离，回退 pid1 不污染 pid2 跑次。"""
    client, headers = env["client"], env["headers"]
    periods = client.get("/api/market/periods", headers=headers).json()["items"]
    pid1, pid2 = periods[0]["id"], periods[1]["id"]

    for pid in (pid1, pid2):
        assert client.post(f"/api/gates/{pid}/close", headers=headers).status_code == 200
        run = client.post(
            "/api/clearings/run", headers=headers, json={"period_id": pid, "run_mode": "formal"}
        )
        assert run.status_code == 200, run.text

    st1_before = _status(env, pid1)
    st2_before = _status(env, pid2)
    gen2_before = st2_before["cache"]["cache_generation"]

    rb = client.post(
        f"/api/market/curves/{pid1}/rollback",
        headers=headers,
        json={"target_version": 1, "reason": "只回退时段一"},
    )
    assert rb.status_code == 200, rb.text

    st2_after = _status(env, pid2)
    assert st2_after["active_version"]["version_no"] == st2_before["active_version"]["version_no"]
    assert st2_after["cache"]["cache_generation"] == gen2_before

    run2 = client.post(
        "/api/clearings/run", headers=headers, json={"period_id": pid2, "run_mode": "formal"}
    )
    assert run2.status_code == 200, run2.text
    rows = client.get("/api/clearings/runs", headers=headers).json()["items"]
    pid2_latest = next(r for r in rows if r["period_id"] == pid2)
    payload2 = json.loads(pid2_latest["payload_json"])
    assert payload2["cache"]["curve_version"] == st2_after["active_version"]["version_no"]
    assert payload2["cache"]["aligned"] is True


def test_formal_run_audit_trail_carries_cache_generation(env):
    """跑出清审计留痕必须带曲线版本与缓存世代，审计页可核对双影。"""
    _setup_marker_v2(env)
    pid = env["pid"]
    client, headers = env["client"], env["headers"]
    client.post(
        f"/api/market/curves/{pid}/rollback",
        headers=headers,
        json={"target_version": 1, "reason": "审计留痕"},
    )
    client.post(
        "/api/clearings/run", headers=headers, json={"period_id": pid, "run_mode": "formal"}
    )
    logs = client.get(
        "/api/audit/logs", headers=headers, params={"action": "跑出清", "limit": 20}
    ).json()["items"]
    assert logs, "缺少跑出清审计"
    detail = json.loads(logs[0]["detail_json"])
    assert detail["curve_version"] == 3
    assert detail["cache_generation"] == 3


def test_three_new_test_files_exist_without_skips():
    """交付物自检：本文件与另外两个 gc_b10 测试文件就位且不含跳过标记。"""
    tests_dir = ROOT / "tests"
    skip_patterns = (
        r"@pytest\.mark\.skip",
        r"@pytest\.mark\.skipif",
        r"(?m)^\s*pytest\.skip\s*\(",
    )
    for name in (
        "gc_b10_bid_cache.py",
        "gc_b10_mirage_cache.py",
        "gc_b10_race_cache.py",
    ):
        path = tests_dir / name
        assert path.exists(), f"缺少 {name}"
        text = path.read_text(encoding="utf-8")
        for pattern in skip_patterns:
            assert not re.search(pattern, text), f"{name} 含跳过标记 {pattern}"
