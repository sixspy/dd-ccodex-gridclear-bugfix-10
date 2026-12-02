"""gridclear-bugfix-10 · 失败测乙：申报曲线页把回退显示成「已清缓存」的假通。

盯的是「缓存假通」模块：回退接口/页面可以嘴硬说缓存已清，但若曲线版本号与
出清缓存世代没有真实推进、热缓存里旧点没被驱逐、核对接口仍能读到旧世代，
那就是幻影通过（mirage）——表面已清，演算照旧读旧点。

本文件与 gc_b10_bid_cache（跑次旧点）、gc_b10_race_cache（互斥双成）分模块，
不用一个万能标志救齐三红。同时静态核对五个页面（申报曲线 / 出清看板 /
交易日历 / 结算流水 / 操作审计）都接到真实的世代状态上。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import curve_cache
from app import app
from db import init_db

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "frontend"
VIEWS = FRONTEND / "js" / "views"

MARKER_UNIT = "U-TH-01"
MARKER_SEG = 2
MARKER_PRICE = 777.0


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr("db.DB_PATH", tmp_path / "gc_b10_mirage.db")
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


def _login(client: TestClient, user: str, password: str) -> dict:
    token = client.post("/api/login", json={"username": user, "password": password}).json()[
        "token"
    ]
    return {"Authorization": f"Bearer {token}"}


def _warm_v2_with_marker(env: dict) -> dict:
    """造出 v2 标记曲线并把缓存暖到 v2/gen2（对齐态）。

    顺序遵守申报闸规则：闸开时改报价/发版本，随后关闸跑正式出清暖缓存。
    """
    c, h, pid = env["client"], env["headers"], env["pid"]
    assert c.post(
        "/api/market/bids",
        headers=h,
        json={
            "period_id": pid,
            "unit_code": MARKER_UNIT,
            "segment_no": MARKER_SEG,
            "price_yuan_mwh": MARKER_PRICE,
            "quantity_mwh": 70,
        },
    ).status_code == 200
    pub = c.post(
        f"/api/market/curves/{pid}/publish",
        headers=h,
        json={"reason": "mirage 测：v2 标记"},
    )
    assert pub.status_code == 200, pub.text
    assert c.post(f"/api/gates/{pid}/close", headers=h).status_code == 200
    run = c.post(
        "/api/clearings/run", headers=h, json={"period_id": pid, "run_mode": "formal"}
    )
    assert run.status_code == 200, run.text
    status = c.get(f"/api/market/curves/{pid}", headers=h).json()
    assert status["cache"]["aligned"] is True
    assert status["cache"]["cache_generation"] == 2
    return status


# --------------------------------------------------------------------------- #
# 乙-1：「已清缓存」必须由世代台账与热缓存真实状态支撑
# --------------------------------------------------------------------------- #


def test_rollback_cleared_claim_is_backed_by_generation_ledger(env):
    """回退后状态接口的 cleared/aligned 必须来自台账，而不是回退响应里的随口标志。"""
    before = _warm_v2_with_marker(env)
    c, h, pid = env["client"], env["headers"], env["pid"]
    gen_before = before["cache"]["cache_generation"]
    assert curve_cache.hot_peek(pid) is not None  # 暖缓存里确有 v2 点

    rb = c.post(
        f"/api/market/curves/{pid}/rollback",
        headers=h,
        json={"target_version": 1, "reason": "mirage：真实失效"},
    )
    assert rb.status_code == 200, rb.text
    rb_cache = rb.json()["cache"]
    assert rb_cache["cleared"] is True
    assert rb_cache["cache_status"] == "invalidated"
    assert rb_cache["cache_generation"] == gen_before + 1

    status = c.get(f"/api/market/curves/{pid}", headers=h).json()
    cache = status["cache"]
    # 台账侧：世代已推进、服务中的仍是旧世代/旧版本 → 绝不允许报「已对齐」
    assert cache["cache_generation"] == gen_before + 1
    assert cache["official_curve_version"] == 3
    assert cache["served_curve_version"] == 2
    assert cache["served_generation"] == gen_before
    assert cache["cache_status"] == "invalidated"
    assert cache["aligned"] is False
    assert cache["cleared"] is True
    # 进程内热缓存必须已被驱逐（旧点不再可服务）
    assert curve_cache.hot_peek(pid) is None
    # 互斥键按规范命名并随状态暴露给申报曲线页
    assert cache["mutex_key"] == "回退清缓存互斥:period-1"


def test_verify_endpoint_rejects_fake_warm_mirage(env):
    """核对接口独立验指纹/世代：伪装成对齐的旧缓存（假通）必须判失败并禁出清。"""
    _warm_v2_with_marker(env)
    c, h, pid = env["client"], env["headers"], env["pid"]

    rb = c.post(
        f"/api/market/curves/{pid}/rollback",
        headers=h,
        json={"target_version": 1, "reason": "mirage：回退"},
    )
    assert rb.status_code == 200

    verify = c.post(f"/api/market/curves/{pid}/cache/verify", headers=h)
    assert verify.status_code == 200
    body = verify.json()
    assert body["ok"] is False
    assert body["checks"]["generation_aligned"] is False
    assert body["checks"]["version_aligned"] is False
    assert body["verdict"] == "cache_invalidated"

    # 注入「假通」：热缓存里塞一份带新世代标签、内容却是 v2 标记旧点的伪缓存
    fake_points = [
        {"unit_code": "U-WD-03", "segment_no": 1, "price_yuan_mwh": 240.0, "quantity_mwh": 60.0},
        {"unit_code": MARKER_UNIT, "segment_no": MARKER_SEG, "price_yuan_mwh": MARKER_PRICE, "quantity_mwh": 70.0},
    ]
    curve_cache.seed_hot_entry_for_test(pid, fake_points, generation=3, curve_version=3)
    # 台账仍是 invalidated；核对必须抓出 hot_fresh / 内容指纹不一致
    verify2 = c.post(f"/api/market/curves/{pid}/cache/verify", headers=h).json()
    assert verify2["ok"] is False
    assert verify2["checks"]["hot_fresh"] is False

    # 出清闸门：带伪缓存的正式跑次必须 409，不得静默读旧点
    run = c.post(
        "/api/clearings/run", headers=h, json={"period_id": pid, "run_mode": "formal"}
    )
    assert run.status_code == 409
    detail = run.json()["detail"]
    assert "对齐" in detail or "世代" in detail or "缓存" in detail


def test_rebuild_makes_cleared_claim_truthful_aligned(env):
    """重建后核对通过、状态转 warm/aligned，页面徽章才能显示「已对齐」而非假清。"""
    _warm_v2_with_marker(env)
    c, h, pid = env["client"], env["headers"], env["pid"]
    c.post(
        f"/api/market/curves/{pid}/rollback",
        headers=h,
        json={"target_version": 1, "reason": "mirage：重建对齐"},
    )
    rebuilt = c.post(f"/api/market/curves/{pid}/cache/rebuild", headers=h)
    assert rebuilt.status_code == 200, rebuilt.text
    body = rebuilt.json()
    assert body["aligned"] is True
    assert body["cache_status"] == "warm"
    assert body["served_curve_version"] == 3
    assert body["served_generation"] == 3

    status = c.get(f"/api/market/curves/{pid}", headers=h).json()
    assert status["cache"]["aligned"] is True
    verify = c.post(f"/api/market/curves/{pid}/cache/verify", headers=h).json()
    assert verify["ok"] is True


def test_viewer_sees_status_but_cannot_rollback_or_rebuild(env):
    """只读角色可看世代状态，回退/重建等写操作 403（页面按钮按 canTrade/canDispatch 收敛）。"""
    c, pid = env["client"], env["pid"]
    vh = _login(c, "viewer", "view123")
    status = c.get(f"/api/market/curves/{pid}", headers=vh)
    assert status.status_code == 200
    assert "cache" in status.json()
    rb = c.post(
        f"/api/market/curves/{pid}/rollback", headers=vh, json={"target_version": 1}
    )
    assert rb.status_code == 403
    rebuild = c.post(f"/api/market/curves/{pid}/cache/rebuild", headers=vh)
    assert rebuild.status_code == 403


# --------------------------------------------------------------------------- #
# 乙-2：申报曲线页及五页前端必须接真实状态（静态契约，防前端写死「已清缓存」）
# --------------------------------------------------------------------------- #


def test_bid_curve_page_binds_real_cache_generation_not_hardcoded_claim():
    """申报曲线页：缓存徽章绑定 cache.aligned/cache_generation，回退走真实接口。"""
    view = (VIEWS / "bid_curves.js").read_text(encoding="utf-8")
    for marker in (
        "curveCacheMap",
        "cache_generation",
        "aligned",
        "curveBadgeText",
        "doRollbackCurve",
        "verifyCurveCache",
        "rebuildCurveCache",
        "回退",
    ):
        assert marker in view, f"申报曲线页缺少真实缓存接线标记：{marker}"
    # 不得出现写死的「缓存已清」成功常量（假通温床）；文案必须经徽章函数/绑定
    assert "cache_cleared: true" not in view
    assert "已清缓存</span>" not in view


def test_api_client_exposes_curve_rollback_chain():
    """前端 API 层必须暴露曲线状态/发布/回退/核对/重建五个调用。"""
    api_js = (FRONTEND / "js" / "api.js").read_text(encoding="utf-8")
    for marker in (
        "curveStatus",
        "publishCurve",
        "rollbackCurve",
        "verifyCurveCache",
        "rebuildCurveCache",
        "/api/market/curves/${periodId}/rollback",
        "/cache/verify",
        "/cache/rebuild",
    ):
        assert marker in api_js, f"api.js 缺少 {marker}"


def test_app_shell_wires_curve_state_into_setup():
    """app.js 必须加载全时段曲线世代映射并实现回退/核对动作且暴露给模板。"""
    app_js = (FRONTEND / "js" / "app.js").read_text(encoding="utf-8")
    for marker in (
        "curveCacheMap",
        "loadAllCurveStatus",
        "doRollbackCurve",
        "verifyCurveCache",
        "rebuildCurveCache",
        "curveBadgeText",
        "ledgerCacheText",
        "filteredAuditRows",
    ):
        assert marker in app_js, f"app.js 缺少接线 {marker}"
    # refreshAll 必须并行加载曲线状态，保证五页首屏就有世代数据
    assert "loadAllCurveStatus()" in app_js


def test_five_pages_reference_gc_b10_cache_chain():
    """五页核对：申报曲线页、出清看板、交易日历、结算流水、操作审计均接缓存链。"""
    expected = {
        "bid_curves.js": ("curveCacheMap", "cache_generation"),
        "clearing_board.js": ("curveCacheMap", "cache_generation", "curveBadgeClass"),
        "calendar_view.js": ("curveCacheMap", "curveBadgeClass"),
        "settlement_ledger.js": ("ledgerCacheText",),
        "audit_view.js": ("filteredAuditRows", "auditActionFilter"),
    }
    for filename, markers in expected.items():
        text = (VIEWS / filename).read_text(encoding="utf-8")
        for marker in markers:
            assert marker in text, f"页面 {filename} 未接入 gc_b10 缓存链标记 {marker}"


def test_audit_page_surface_rollback_cache_actions(env):
    """审计服务与操作审计页：回退/失效/争用动作入审计且聚合接口可统计。"""
    _warm_v2_with_marker(env)
    c, h, pid = env["client"], env["headers"], env["pid"]
    rb = c.post(
        f"/api/market/curves/{pid}/rollback",
        headers=h,
        json={"target_version": 1, "reason": "审计页核对"},
    )
    assert rb.status_code == 200

    rollback_logs = c.get(
        "/api/audit/logs", headers=h, params={"action": "曲线回退", "limit": 20}
    ).json()["items"]
    assert rollback_logs, "操作审计缺少「曲线回退」留痕"
    detail = json.loads(rollback_logs[0]["detail_json"])
    assert detail["new_version"] == 3
    assert detail["cache_generation"] == 3

    invalid_logs = c.get(
        "/api/audit/logs", headers=h, params={"action": "曲线缓存失效", "limit": 20}
    ).json()["items"]
    assert invalid_logs, "操作审计缺少「曲线缓存失效」留痕（回退与失效同提交的证据）"
    invalid_detail = json.loads(invalid_logs[0]["detail_json"])
    assert invalid_detail["generation_after"] == 3

    summary = c.get("/api/audit/clearing_summary", headers=h).json()["items"]
    actions = {row["action"]: row["cnt"] for row in summary}
    assert actions.get("曲线回退", 0) >= 1
    assert actions.get("曲线缓存失效", 0) >= 1

    audit_view = (VIEWS / "audit_view.js").read_text(encoding="utf-8")
    assert "曲线回退" in audit_view or "auditActionOptions" in (
        FRONTEND / "js" / "app.js"
    ).read_text(encoding="utf-8")


def test_no_skip_markers_and_file_substantial():
    """交付约束：乙文件自身不得跳过，且三个 gc_b10 测试文件均为实质用例（>110 行）。"""
    tests_dir = ROOT / "tests"
    skip_patterns = (
        r"@pytest\.mark\.skip",
        r"@pytest\.mark\.skipif",
        r"(?m)^\s*pytest\.skip\s*\(",
    )
    for name in ("gc_b10_bid_cache.py", "gc_b10_mirage_cache.py", "gc_b10_race_cache.py"):
        text = (tests_dir / name).read_text(encoding="utf-8")
        for pattern in skip_patterns:
            assert not re.search(pattern, text), f"{name} 含跳过标记 {pattern}"
        assert len(text.splitlines()) > 110, f"{name} 行数不足 110：{len(text.splitlines())}"
    # 测试函数数量要有分量
    mirage = (tests_dir / "gc_b10_mirage_cache.py").read_text(encoding="utf-8")
    assert len(re.findall(r"^def test_", mirage, flags=re.MULTILINE)) >= 7
